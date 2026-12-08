# Optional age restriction (Didit): design

**Date:** 2026-12-08
**Status:** Awaiting approval

## Intent

Countries are setting different age limits for social media (under 16, under 18,
under 21, or none). An operator needs to be able to switch an age restriction on
for their instance without FaceChan having any opinion about the age itself.

## Goals

- One switch in Site Settings, **off by default** (it needs the operator's own
  Didit account).
- The age rule lives entirely in the operator's Didit workflow. FaceChan stores
  and displays no age for this feature.
- With the switch on, only people who passed the check can take part.
- With the switch off, behaviour is exactly as today.

## Non-goals

- Blocking logged-out reading of public boards.
- Replacing the registration tickbox (`require_age_confirmation`, `minimum_age`)
  or the NSFW gate (`age_verified`). They stay as they are and stay separate.
- Choosing a Didit workflow by visitor country.
- Providers other than Didit.
- Checking the age of remote (federated) authors.

## Anti-goals

- FaceChan handling or storing selfies, documents or dates of birth.
- A switch that looks on but lets unverified people post.

## Approaches

1. **Didit hosted page (chosen).** Redirect out, result by webhook. Images never
   touch the operator's server and any ID fallback is part of the workflow. Same
   shape as the TelosGym integration.
2. **Selfie uploaded through FaceChan to Didit's API.** Users stay on the site,
   but every operator handles face images, the age threshold moves into FaceChan,
   and there is no built-in ID fallback.

## Settings

- `SiteSettings.require_age_verification` (bool, default `False`), in the
  Safety & Compliance admin section.
- Environment: `DIDIT_API_KEY`, `DIDIT_WORKFLOW_ID`, `DIDIT_WEBHOOK_SECRET`, and
  `SITE_URL` (where Didit sends the user back; defaults to `FEDERATION_BASE_URL`).
- Admin refuses to turn the switch on unless the three Didit values are set. If
  they are removed later, the restriction stays in force.
- The public site settings response includes the switch.

## Data

`AgeVerification`: one per user, with `status` (`not_started`, `pending`,
`approved`, `declined`), `session_id`, `verified_at` and timestamps. Nothing else.

## Flow

- `GET /api/age-verification/status/`: current status. A `pending` record more
  than two minutes old is re-checked with Didit, at most once per two minutes.
- `POST /api/age-verification/start/`: creates a session and returns Didit's URL.
  Does nothing for `approved` or `declined`. A `pending` session is looked up
  first, and one `In Review` is not replaced. Limited to 10 an hour per user.
  `vendor_data` is the user id; the return URL is built on the server from
  `SITE_URL`.
- `POST /api/age-verification/webhook/`: public, signature-checked. Verifies
  `X-Signature-V2` over canonical JSON (sorted keys, compact, Unicode kept,
  whole floats as integers) and rejects timestamps more than 300 seconds out, per
  https://docs.didit.me/integration/webhooks.
- Didit status mapping: `Approved` to approved; `Declined` to declined;
  `Abandoned` and `Expired` to not_started; anything else stays pending.
  `Kyc Expired` returns the user to not_started.
- Start and status return a clear "not available" error if Didit is not
  configured or unreachable.

## What an unverified account can do (switch on)

Enforced in one place, in `SanctionAwareTokenAuthentication`, so that new write
endpoints are covered without remembering to add a check.

- **Blocked:** every other write request (posting, replying, reacting, editing,
  communities, invites, avatar and profile changes, watching), and all of
  `/api/conversations/`, reading included.
- **Allowed:** all other reads; register and login; the age-verification
  endpoints; reporting content; deleting; password change; the NSFW
  confirmation; marking a thread seen; leaving conversations and communities.
  In private messages: reporting a message and deleting their own.
- The block is a 403 carrying `age_verification_required: true`.
- Django superusers are exempt so the operator cannot lock themselves out.
- Existing accounts are treated the same as new ones.

## Frontend

- When the API returns the flag, or a signed-in user is unverified, show a panel
  with a "Verify your age" button and a short note that Didit runs the check and
  this site keeps only pass or fail. No age is named.
- On return from Didit, poll status until it settles or two minutes pass, then
  offer "Check again".
- A declined user is told to contact the moderation contact.

## Admin

`AgeVerification` is listed with status filters. Staff can approve or delete a
record (to allow a retry), and bulk-reset records after tightening the Didit
workflow, because earlier approvals do not expire on their own.

## Docs

`COMPLIANCE.md` (setup, Didit retention settings, cost, that the operator's
workflow must match their law, onion instances send users to clearnet Didit),
`.env.example`, compose files, `README.md`, `ROADMAP.md`.

## Testing

Switch off changes nothing; blocked and allowed lists; superuser exemption; admin
validation; each status transition; webhook with good, tampered and stale
signatures; Didit not configured. Didit calls are mocked. A real sandbox
round-trip needs the operator's keys and is a manual step.

## Left to the builder

Module layout, component styling and wording within the above.
