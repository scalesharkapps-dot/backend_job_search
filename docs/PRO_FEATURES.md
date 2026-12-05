# SharkHire Pro (backend) — without payment

No payment system is integrated yet: RevenueCat is not operational, and Google Play Billing / Apple IAP
are not implemented. Until they are, Pro is unlocked for testing with a **temporary Pro test access key**.

## 1. Who is Pro — one central check

`AccessDecision.is_pro` (`app/services/billing/subscriptions.py`, computed by `evaluate_access`) is the only
Pro answer. `require_app_access` (`app/api/deps.py`) publishes it once per request
(`plan_access.set_pro_for_request`) and every Pro-only feature reads that value. Nothing the client sends
(fields, query parameters, headers) can change it.

| `pro_source` | When | Notes |
|---|---|---|
| `staff` | role in `SUBSCRIPTION_EXEMPT_ROLES` (default `admin`) | existing behaviour |
| `subscription` | RevenueCat-verified `app_access` entitlement | existing code, **not operational** until store billing is integrated |
| `test_access` | active row in `pro_test_access` **and** `PRO_TEST_ACCESS_ENABLED=true` | temporary, removable |
| `null` | otherwise (Free) | |

Test access is stored in its own table (`pro_test_access`, migration `0014`), never as a subscription:
`entitlement_active` stays `false` for testers, and turning `PRO_TEST_ACCESS_ENABLED` off removes every
test grant at once without touching paid-subscription logic. Testers keep using the app after the
3-day trial ends (`access_status: "pro_test_access"`).

## 2. Pro features

| Feature | Free | Pro |
|---|---|---|
| Remote jobs (`REMOTE_JOBS_PRO_ONLY=true`) | `remote_jobs_only=true` / `remote=true` / `remote_only=true` / `remote_preference=remote_only` -> `403 PRO_FEATURE_REQUIRED` (before any provider call); remote listings removed from results and refused by id | remote filter on JSearch and Techmap, SharkHire listings, saved jobs, recommendations, job details |
| Job search | per-minute anti-abuse limits only | same: **no daily, monthly or count limit**, any country (`country=us,gb,de,...`, `city`, `location`) on JSearch and Techmap |

| Application links (`POST /jobs/{job_id}/apply-link`) | `APPLICATION_LINK_DAILY_LIMIT` (5) different jobs per rolling 24 h, then `429 DAILY_APPLICATION_LIMIT_REACHED` | unlimited |
| Inline apply links in listings/details (`HIDE_APPLY_LINKS_FOR_FREE_USERS=true`) | withheld; only via the apply-link endpoint | included |

The remote-job restriction and the application-link benefits already existed (commit `041b20e` and the
application-link limit); this work makes them follow the central check, so they now also unlock for
staff and **for temporary Pro testers**. Testers therefore get every existing Pro benefit, including
unlimited application links and inline apply links, because `require_app_access` publishes the same
`AccessDecision.is_pro` answer to all of them; nothing is granted separately for test access. The Free
application-link limit itself is unchanged.

**Search limits.** The backend has **no daily/monthly search quota** for any plan (verified in this
repository: there is no search-count table, setting or check). The only search limits are
`RATE_LIMIT_SEARCH_PER_MINUTE` (per user and per IP, default 20/minute) and the provider budget guards
(`JSEARCH_GLOBAL_CALLS_PER_MINUTE`, `TECHMAP_CALLS_PER_MINUTE`, RapidAPI plan reserve). They apply to
every account, protect the RapidAPI subscriptions from bursts, and are not search quotas; Pro accounts
are not exempt from them. A future Free-plan search quota should check `plan_access.is_pro()` (or
`request.state.pro_source`) so Pro stays unlimited.

**Worldwide.** No plan-based geographic restriction exists: the requested `country` (ISO-2), `city`
and `location` are passed to both providers unchanged. A country is inferred from `location`/`city`
only when `country` is omitted, and `JSEARCH_DEFAULT_COUNTRY` (empty by default) is the last fallback.

## 3. Temporary Pro test access

### Configuration (Render environment; never committed)

| Variable | Default | Meaning |
|---|---|---|
| `PRO_TEST_ACCESS_ENABLED` | `false` | master switch: `false` refuses activation and ignores all existing grants |
| `PRO_TEST_ACCESS_KEY` | unset | secret, **at least 24 characters**; shorter/unset -> `503 pro_test_access_not_configured` |
| `PRO_TEST_ACCESS_DURATION_DAYS` | `30` | grant lifetime from activation; `0` = until revoked or disabled |

Generate a key, for example: `python -c "import secrets; print(secrets.token_urlsafe(32))"`.
The key is compared in constant time, never stored, logged or returned. Share it only with testers.
Startup logs a warning (names only) while the flag is on.

### Endpoints (all require `Authorization: Bearer <access_token>`)

| Method | Path | Who | Purpose |
|---|---|---|---|
| `POST` | `/api/v1/pro-test-access/activate` | signed-in user | activate with `{"test_key": "..."}` |
| `GET` | `/api/v1/pro-test-access` | signed-in user | own test-access status + `is_pro` / `pro_source` |
| `DELETE` | `/api/v1/pro-test-access` | signed-in user | turn own test access off (can re-activate) |
| `GET` | `/api/v1/admin/users/{user_id}/pro-test-access` | admin | a user's test-access status |
| `DELETE` | `/api/v1/admin/users/{user_id}/pro-test-access?block_reactivation=true` | admin | revoke; by default also blocks re-activation (`false` lifts the block) |

The self-service endpoints act only on the caller (there is no user id input). Activation requests
with any other field (e.g. `"is_pro": true`) are rejected with `422`. Activation and revocation are
single atomic statements and are written to the admin audit log (previous and new state).
`DELETE /pro-test-access` on an already revoked grant changes nothing and writes no audit entry: an
admin revocation, its `revoked_by: "admin"` and its re-activation block are kept.

Brute-force protection: per IP `RATE_LIMIT_AUTH_PER_MINUTE` (default 10/minute) and per account
5 attempts per 15 minutes (`429`). Limits are in memory per process (as for every rate limit here).

`GET /api/v1/subscriptions/status` now also returns `is_pro` and `pro_source`, and `access_status`
can be `pro_test_access`.

### Errors

| HTTP | `error.code` | Meaning |
|---|---|---|
| 403 | `PRO_TEST_ACCESS_DISABLED` | `PRO_TEST_ACCESS_ENABLED` is false |
| 403 | `INVALID_PRO_TEST_KEY` | wrong key |
| 403 | `PRO_TEST_ACCESS_REVOKED` | an admin revoked it and blocked re-activation |
| 404 | `pro_test_access_not_found` | revoke: the account has no test access |
| 422 | `validation_error` | missing `test_key` or extra fields |
| 429 | `rate_limited` | too many attempts (`Retry-After` header) |
| 503 | `pro_test_access_not_configured` | flag on but key missing/too short |

### Examples (for the Flutter developer)

```http
POST /api/v1/pro-test-access/activate
Authorization: Bearer <access_token>
Content-Type: application/json

{"test_key": "<key shared privately>"}
```
```json
{
  "success": true,
  "message": "Pro test access activated",
  "data": {
    "access_type": "pro_test",
    "test_access_enabled": true,
    "active": true,
    "granted_at": "2026-12-05T10:00:00Z",
    "expires_at": "2027-01-04T10:00:00Z",
    "revoked_at": null,
    "revoked_by": null,
    "reactivation_blocked": false
  },
  "error": null
}
```
```http
GET /api/v1/pro-test-access
```
```json
{"success": true, "message": "...", "data": {"access_type": "pro_test", "test_access_enabled": true,
 "active": true, "granted_at": "...", "expires_at": "...", "revoked_at": null, "revoked_by": null,
 "reactivation_blocked": false, "is_pro": true, "pro_source": "test_access"}, "error": null}
```
Wrong key:
```json
{"success": false, "message": "The Pro test access key is not valid.", "data": null,
 "error": {"code": "INVALID_PRO_TEST_KEY", "message": "The Pro test access key is not valid.", "details": null, "request_id": "..."}}
```
Free user asking for remote jobs (unchanged contract):
```json
{"success": false, "message": "Remote job access is available exclusively to Pro members. Upgrade to Pro to explore remote opportunities.",
 "data": {"code": "PRO_FEATURE_REQUIRED", "feature": "remote_jobs", "upgrade_available": true},
 "error": {"code": "PRO_FEATURE_REQUIRED", "...": "..."}}
```

### Flutter changes needed (not made here)

1. A hidden/tester-only screen to enter the key and call `POST /pro-test-access/activate`; show the
   error codes above.
2. Decide Pro UI from `is_pro` (`GET /pro-test-access` or `GET /subscriptions/status`), not locally.
   Refresh it after activation and on app start.
3. Show the remote-jobs toggle only when `is_pro`, and still handle `403 PRO_FEATURE_REQUIRED`.
4. Optional: "turn off Pro test access" (`DELETE /pro-test-access`).

## 4. Removing the testing mechanism later

Set `PRO_TEST_ACCESS_ENABLED=false` (instant, no deploy). To remove the code: delete
`app/api/v1/pro_test_access.py`, the admin endpoints, `app/services/pro_access.py` test-access functions,
the `pro_test_access` branch in `evaluate_access`, and add a migration dropping the table. The paid
entitlement path (`pro_source: "subscription"`) does not depend on any of it.
