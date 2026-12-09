# Production Deployment Guide

Nothing has been deployed. This guide prepares a deployment; steps marked 🔑 need company-owned
credentials or administrator access.

## 1. Required infrastructure
- A container host with HTTPS termination (e.g. Render, Fly.io, Railway, AWS ECS/App Runner, Google Cloud Run, a VM
  with Caddy/Nginx). The image listens on `$PORT` (8000) over HTTP; TLS is terminated by the platform/proxy.
- 🔑 A Supabase project (PostgreSQL + Auth + Storage).
- 🔑 A RapidAPI subscription to JSearch.
- A scheduler for maintenance jobs (platform cron, GitHub Actions schedule, or system cron).

## 2. Python version
3.11 (image base `python:3.11-slim`).

## 3. Environment variables
See [ENVIRONMENT_CONFIGURATION.md](ENVIRONMENT_CONFIGURATION.md). Production **must** set `APP_ENV=production`,
`DATABASE_URL`, `APP_SECRET_KEY` (≥32 random chars), `SUPABASE_URL`, `SUPABASE_ANON_KEY`, `STORAGE_BACKEND=supabase`,
`SUPABASE_SERVICE_ROLE_KEY`, `JSEARCH_API_KEY`, `LOG_JSON=true`. The container refuses to start (exit 1, clear list
of problems) when these are missing (`python -m app.preflight`).
Leave `ENABLE_DOCS` unset (or `false`) in production: `/docs`, `/redoc` and `/openapi.json` then return 404.
Setting `ENABLE_DOCS=true` publishes them and logs a startup warning.

**Auth e-mail flows (required for forgot-password and verification links; the app still starts without them):**

| Variable | Value | Used by |
|---|---|---|
| `SUPABASE_URL` | `https://<project-ref>.supabase.co` | every Supabase Auth call |
| `SUPABASE_ANON_KEY` | the project's anon/publishable key | signup, login, resend, **forgot-password** (`/auth/v1/recover`) |
| `SUPABASE_SERVICE_ROLE_KEY` | secret service-role key | Storage, admin ban/unban, account deletion (not forgot-password) |
| `AUTH_PASSWORD_RESET_REDIRECT_URL` | `sharkhire://auth/reset-password` | `redirect_to` of every recovery e-mail |
| `AUTH_EMAIL_REDIRECT_URL` | `sharkhire://auth/callback` | `redirect_to` of verification e-mails |

Enter values without quotes. When `AUTH_PASSWORD_RESET_REDIRECT_URL` is missing, startup logs
`Auth e-mail configuration: AUTH_PASSWORD_RESET_REDIRECT_URL is not set …`, and every forgot-password call returns
`503 password_reset_not_configured` with an ERROR log line naming the variable. It never falls back to localhost.

## 4. Supabase project 🔑
1. **Auth → Providers**: enable Email. Decide whether email confirmation is required.
2. **Auth → URL Configuration**: add the app deep links (`sharkhire://auth/callback`, `sharkhire://auth/reset-password`,
   or `sharkhire://**`) to Redirect URLs; set the same values in `AUTH_EMAIL_REDIRECT_URL` / `AUTH_PASSWORD_RESET_REDIRECT_URL`.
   Set **Site URL** to a real URL, not `http://localhost:3000`: Supabase uses it when a redirect is not allowed.
   **Auth → Emails → SMTP**: configure custom SMTP for production. The built-in mailer sends only a few e-mails per
   hour (`429 RATE_LIMITED`) and only to project team members (`503 email_delivery_unavailable`).
   SharkHire uses **Resend** (domain `scaleshark.pro` verified in Resend). Enable *Custom SMTP* with:

   | Supabase field | Value |
   |---|---|
   | Sender email | `noreply@scaleshark.pro` |
   | Sender name | `SharkHire` |
   | Host | `smtp.resend.com` |
   | Port | `465` (SSL) — or `587` (STARTTLS) |
   | Username | `resend` |
   | Password | the Resend API key (sending access is enough) |

   The backend never sends e-mail itself: signup verification (`/auth/signup`), resend-verification and
   forgot-password call Supabase Auth, and Supabase delivers through this SMTP server with its own templates
   and links. The backend does not read a `RESEND_API_KEY`; the key belongs in this Supabase setting. After saving,
   raise **Auth → Rate Limits → "Rate limit for sending emails"** to suit production traffic (the backend still
   applies its own per-IP/per-address limits and the 3-emails-per-verification-cycle rule).
3. **JWT signing keys**: prefer asymmetric (ES256/RS256) keys — the API reads the JWKS automatically. The current
   SharkHire project signs with **ES256** (verified 2026-11-16). Only legacy HS256 projects need `SUPABASE_JWT_SECRET`
   **and** `HS256` in `SUPABASE_JWT_ALGORITHMS`.
4. **Connect → Session pooler**: copy that URI (IPv4, port 5432, `postgresql://postgres.<ref>:…@aws-…pooler.supabase.com`)
   and add `?sslmode=require`. The direct host `db.<ref>.supabase.co` is IPv6-only and fails on most IPv4 hosts.
   With the transaction pooler (6543) also set `DB_USE_PGBOUNCER=true`.
5. **Data API**: **intentionally disabled** on the SharkHire project — SharkHire never uses PostgREST, so `/rest/v1`
   errors (e.g. `PGRST002`) are expected; do not enable it or change Exposed schemas. Migration 0007 still enables
   RLS (no policies) and revokes `anon`/`authenticated` privileges as defence in depth. See [SUPABASE_SETUP.md](SUPABASE_SETUP.md).

## 5. Database migrations
Run before starting new app versions (one-off job using the same image):
```bash
docker run --rm --env-file prod.env sharkhire-api:<tag> alembic upgrade head
```
Take a backup first ([DATABASE_BACKUP_AND_RECOVERY.md](DATABASE_BACKUP_AND_RECOVERY.md)). Migrations 0001–0008 were
verified (upgrade → `alembic check` → downgrade → upgrade) on PostgreSQL 16 locally, and **applied to the SharkHire
Supabase database on 2026-11-16 (0008 the same day)** (PostgreSQL 17.11 via the Session pooler; `alembic check` clean). Verify any
database with `python scripts/verify_supabase_db.py` (structure, RLS, API-role privileges, CRUD with its own rows).
Never run the pytest suite with `TEST_DATABASE_URL` pointing at Supabase — it drops and recreates all tables.
Recommended: enable **Database → SSL configuration → Enforce SSL** (the pooler currently also accepts non-TLS clients). The app tables live in `public`; Supabase's `auth` schema is never modified.

## 6. Supabase Storage 🔑
Status: both buckets were **created on the SharkHire project on 2026-11-16** (private; `cvs` 5 MB PDF/DOCX,
`media` 2 MB JPEG/PNG/WebP) and verified end-to-end. For a new project: create two **private** buckets: `cvs` and `media` (names configurable). Do not make them public. The API uploads with
the service-role key and serves files only through short-lived signed URLs (`SIGNED_URL_TTL_SECONDS`, default 300).
Recommended bucket limits: `cvs` 5 MB, `application/pdf` + DOCX MIME; `media` 2 MB, image/jpeg|png|webp.

## 7. JSearch 🔑
Subscribe on RapidAPI, set `JSEARCH_API_KEY`. Default endpoint `/search-v2` (cursor pagination); legacy `/search`
supported via `JSEARCH_SEARCH_PATH=/search`. Tune `JSEARCH_GLOBAL_CALLS_PER_MINUTE` to your plan (it is per process;
total = value × processes).

**Techmap (second provider, optional):** subscribe to "Daily International Job Postings" (Techmap) on RapidAPI and
set `TECHMAP_API_KEY` (and `TECHMAP_API_HOST=daily-international-job-postings.p.rapidapi.com`). `GET /api/v1/jobs/search`
then queries both providers concurrently, merges and de-duplicates them (each item has `source` `jsearch` or
`techmap`; `pagination.providers` shows per-provider status), and still answers when one provider fails.
Cost control: each Techmap request is billed against the plan (Basic: 100 requests/month) and overage is
**billed, not blocked**. The backend caches Techmap results for `TECHMAP_CACHE_TTL_SECONDS` (6 h), fetches one
Techmap page (10 jobs) per search page, and stops calling when RapidAPI reports `TECHMAP_QUOTA_RESERVE` or fewer
requests left. Techmap is skipped for filters it cannot apply (experience, radius, publisher exclusion,
contractor/intern types). Leave the key empty to run JSearch only. Run `alembic upgrade head` (migration 0012
allows the `techmap` source).

## 8. Build the image
```bash
docker build -t sharkhire-api:1.0.0 .
```
Multi-stage, slim base, non-root user `app`, no `.env`/tests/docs/uploads in the image (`.dockerignore`).

## 9. Start the container
```bash
docker run -d --name sharkhire-api --env-file prod.env -p 8000:8000 -e WEB_CONCURRENCY=2 sharkhire-api:1.0.0
```
Workers: start with 2 per CPU core-ish; recommendations are CPU-bound. Graceful shutdown on SIGTERM (20 s).
No `--reload` in production.

## 10. HTTPS & domain 🔑
Point the domain to the platform/proxy, enable TLS (Let's Encrypt/managed certs).

### Client IP behind a proxy (per-IP rate limits) 🔑

**Not verified for any hosting platform, including Render.** Render's documentation does not describe how
its proxy handles `X-Forwarded-For` or how many hops it adds; that must be checked on the real deployment.

The image ships **fail-closed**: it does not set `TRUST_PROXY_HEADERS` (default `false`), so the client IP is
the TCP peer. A client cannot forge that, but behind a proxy the peer is the proxy, so **all clients share one
per-IP rate-limit bucket** (e.g. 10 logins/minute for everyone). Production logs a startup warning while this is
the case. Do not open the service to real users in this state; verify, then configure:

| Proxy behaviour (what the app receives) | Setting | Result |
|---|---|---|
| Each proxy **appends** the address it saw (`<client values>, <real IP>`) | `TRUST_PROXY_HEADERS=true`, `TRUSTED_PROXY_HOPS` = number of appending proxies | per-client buckets; forged values ignored |
| The proxy **overwrites** the header with the real IP | `TRUST_PROXY_HEADERS=true`, `TRUSTED_PROXY_HOPS=1` | per-client buckets |
| The proxy **passes the client's header through** or **sets it only when absent** | keep `TRUST_PROXY_HEADERS=false` | trusting it would let a client choose its IP and bypass every per-IP limit; no application code can detect this |
| No `X-Forwarded-For` | keep `false` | shared bucket |

Rules (locally verified against a real uvicorn with the image's flags, `tests/test_proxy_matrix.py`): the client
IP is the entry `TRUSTED_PROXY_HOPS` places from the **right**; entries left of it are ignored **only if** every
proxy appends or overwrites. Too few hops, a missing header, or a proxy entry that is not a bare IP (e.g.
`1.2.3.4:5678`) fails closed (shared bucket). **Too many hops is forgeable**: never set more than were verified.
uvicorn runs with `--no-proxy-headers`, so it never substitutes the left-most (client-controlled) entry.
Counters are per process: with `WEB_CONCURRENCY=2` a client gets up to 2 × each limit
(`tests/test_two_workers.py`).

**Verify (manual, on the deployed service, from a network whose public IP you know):**
1. With an admin token, call `GET /api/v1/admin/proxy-diagnostics` twice: without `X-Forwarded-For`, then with
   `X-Forwarded-For: 203.0.113.250` (a made-up documentation address).
2. Read `data.x_forwarded_for` from the second call:
   * `["203.0.113.250", "<your IP>"]`: the proxy appends. `TRUSTED_PROXY_HOPS` = the number of entries after the
     made-up one that the platform added (here 1; compare with the first call).
   * `["<your IP>"]`: the proxy overwrites. Use `TRUSTED_PROXY_HOPS=1`.
   * `["203.0.113.250"]` or the header missing your IP: pass-through or set-if-absent. **Keep
     `TRUST_PROXY_HEADERS=false`** and resolve this at the proxy level before going live.
   * empty: the proxy adds no header. Keep `false`.
3. After setting the variables and redeploying, call it again with the made-up header: `resolved_client_ip`
   must be your real IP, never `203.0.113.250`.
4. Rate-limit check that tells forging apart from a shared bucket (uses a fake token, so no e-mail is sent and no
   account is touched): from network 1, send 25 × `POST /api/v1/auth/reset-password` with body
   `{"access_token": "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxx", "new_password": "Abcdefg12"}`, each with a different
   `X-Forwarded-For` (`203.0.113.1`, `203.0.113.2`, …).
   * Never `429`: forgeable. Set `TRUST_PROXY_HEADERS=false` immediately.
   * `429` after at most 2 × `RATE_LIMIT_AUTH_PER_MINUTE` (two workers): then, within the same minute, send 2
     requests from **network 2** (e.g. a phone hotspot). `401` = per-client buckets (correct). `429` = shared
     bucket (too few hops or no header).

`X-Forwarded-Proto` (`TRUST_FORWARDED_PROTO`, default `true`) is handled separately: only `http`/`https`, the
right-most value, and it affects only the scheme of the requester's own redirect URLs (e.g. FastAPI's
trailing-slash `307`), never the client IP. Whether the platform sends it is also unverified; without it,
redirects use `http://`.

Set `PUBLIC_BASE_URL=https://<domain>`. CORS is irrelevant for native apps; leave `CORS_ORIGINS` empty unless a web
client exists.

## 11. Health checks
- Liveness: `GET /health` (process up; used by the Docker `HEALTHCHECK`).
- Readiness: `GET /api/v1/health/database` (200 only if `SELECT 1` succeeds, else 503).
- Auth e-mail configuration: `GET /api/v1/health/auth`. Returns 200 `{"status": "ok", "password_reset": "configured", …}`,
  or 503 `misconfigured` naming the missing variable (never its value). It does not check Supabase Dashboard settings.

## 12. Logging
`LOG_JSON=true` emits one JSON line per event with timestamp, level, request_id, method, path, status, duration.
Query strings, tokens, passwords and keys are never logged (redaction filter). Ship stdout to your platform's log
service.

## 13. Monitoring 🔑
Not configured (no credentials/subscription). Recommended: uptime check on `/api/v1/health/database`; alert on 5xx
rate and p95 latency from logs; optional Sentry (`sentry-sdk[fastapi]`) — add only with a DSN.

## 14. Backups
Supabase daily backups (plan-dependent) + PITR on paid plans. See the backup guide.

## 15. Rollback
1. Redeploy the previous image tag (keep the last 3 tags).
2. If the failed release ran a migration, run `alembic downgrade <previous_revision>` **only** after confirming the
   downgrade does not drop data you need — otherwise restore from backup.
3. Verify `/api/v1/health/database` and a smoke test (login, search, recommendations).

## Scheduled maintenance
Daily: `python -m app.scripts.maintenance` (expires SharkHire jobs past their deadline, purges old search cache,
retries billing webhooks, finishes account deletions that stopped half-way).
