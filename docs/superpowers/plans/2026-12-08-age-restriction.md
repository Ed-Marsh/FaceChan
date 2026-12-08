# Optional Age Restriction Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** A switchable, Didit-backed age restriction, off by default.

**Architecture:** The rule "is this user restricted" lives in `core/age_verification.py`. The token authentication class and the private-thread permission both ask it. Didit calls and signature checking live in `core/didit_client.py`.

**Tech Stack:** Django 5.2, DRF, httpx, React 18.

**Spec:** `docs/superpowers/specs/2026-12-08-age-restriction-design.md`

## Global Constraints

- `SiteSettings.require_age_verification` defaults to `False`; off means behaviour as before.
- No age is stored or displayed for this feature.
- Environment: `DIDIT_API_KEY`, `DIDIT_WORKFLOW_ID`, `DIDIT_WEBHOOK_SECRET`, `SITE_URL` (defaults to `FEDERATION_BASE_URL`).
- Tests mock Didit; no real network calls.

## Review Focus

- An unverified DM participant reads the conversation through `/api/threads/<id>/posts/`: refused.
- A late `In Progress` webhook arrives after `Approved`: stays approved.
- A signed webhook with a missing or unknown `session_id`: 200, no row changed.
- A non-ASCII signature header or non-JSON body: 400, not 500.
- Didit is unreachable at start: 503, record not left `pending`.

---

### Task 1: Model, settings, Didit client

**Files:** Modify `core/models.py`, `core/serializers.py`, `facechan/settings.py`; create `core/didit_client.py`, `core/age_verification.py`, `core/migrations/0051_*`; test `core/tests_age.py`.

**Produces:**
- `AgeVerification(user OneToOne related_name='age_verification', status, session_id, verified_at, created_at, updated_at)`
- `didit_client.is_configured() -> bool`, `create_session(user_id, callback) -> tuple[str, str]`, `get_decision(session_id) -> dict`, `verify_webhook(payload: dict, headers) -> None`; exceptions `DiditError`, `DiditNotConfigured(DiditError)`, `DiditSignatureError(DiditError)`
- `age_verification.is_restricted(user) -> bool`, `apply_status(record, didit_status: str) -> None`

- [ ] Tests: default off; `SiteSettings.full_clean()` rejects the switch without all three Didit values; signature accepts canonical form (non-ASCII, `80.0` as `80`), rejects tampered, stale (>300 s) and non-ASCII signatures; status mapping, including that `In Progress` never downgrades `approved`/`declined` and `Kyc Expired` resets.
- [ ] See them fail, implement, see them pass, commit.

### Task 2: Enforcement

**Files:** Modify `core/authentication.py`, `core/permissions.py`; test `core/tests_age.py`.

**Consumes:** `is_restricted(user)`.

- [ ] Tests: switch off changes nothing; unverified gets 403 with `age_verification_required is True` on writes and on all of `/api/conversations/`; reads, login, register, report, DELETE, password change, age-confirm, mark-seen pass; approved and superuser pass; DM via thread posts refused.
- [ ] See them fail, implement (method plus path allowlist in `authenticate()`), see them pass, commit.

### Task 3: Endpoints and admin

**Files:** Create `core/age_views.py`; modify `facechan/urls.py`, `core/admin.py`; test `core/tests_age.py`.

**Produces:**
- `GET /api/age-verification/status/` -> `{required: bool, status: str}` (`required` is `is_restricted(user)`)
- `POST /api/age-verification/start/` -> `{verification_url}` or `{status}`; 503 `{error}`
- `POST /api/age-verification/webhook/` -> 200 / 400 / 503
- Return URL: `SITE_URL + '/verify-age'`

- [ ] Tests: each start branch; unreachable Didit; stale pending refresh, once per 2 minutes; webhook good, bad, unknown session, non-JSON; admin approve and reset actions; switch field in admin.
- [ ] See them fail, implement, see them pass, commit.

### Task 4: Frontend

**Files:** Create `frontend/src/pages/VerifyAge.jsx`, `frontend/src/components/AgeVerificationBanner.jsx`; modify `App.jsx`, `context/SiteSettingsContext.jsx`, `App.css`.

- [ ] Route `/verify-age` holds the whole flow (explain, start, poll every 4 s up to 2 min, check again, declined with moderation contact).
- [ ] Banner under the navbar for a signed-in restricted user, linking there; also reacts to any 403 carrying the flag.
- [ ] `npm run build` passes; commit.

### Task 5: Docs and deploy config

**Files:** `.env.example`, `docker-compose.yml`, `docker-compose.prod.yml`, `COMPLIANCE.md`, `README.md`, `ROADMAP.md`.

- [ ] Pass the four variables to the backend services; document setup; `python manage.py check` and full tests; commit and push.
