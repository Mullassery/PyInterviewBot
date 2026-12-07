# Assessments, integrity and recruiting workflow

These features sit around the voice interview. Each one produces evidence or
signals for a person to review. None of them rejects or advances a candidate
on its own.

## Candidate token

`POST /sessions` returns `candidate_token` next to `session_token`. The
gateway forwards it to the browser in a `{"type":"session"}` message. Only its
hash is stored. The token works only on `/candidate/sessions/{id}/*`, which
lets the candidate record consent, send integrity events, list coding tasks
and submit code. It cannot read transcripts, scores or reports. Recruiter API
keys are refused on candidate routes.

## Coding exercises

Templates can carry `coding_tasks` (`coding_tasks.py`). The built-in tasks
are:

| Template | Task | Language | Rubric node |
|---|---|---|---|
| `backend_engineer` | `dedupe_events` | Python | `failure_handling` |
| `data_engineer` | `late_orders` | SQL | `data_quality` |

Candidates see the prompt, starter code and visible test inputs. Hidden tests
report only a pass count, and expected values never leave the server.

The runner is set by `PYINTERVIEWBOT_CODE_RUNNER`:

| Value | Behaviour |
|---|---|
| `disabled` (default) | Submissions return 503; the task shows as unavailable. |
| `docker` | One container per run: `--network=none`, read-only root, tmpfs, memory/pid/CPU limits, all capabilities dropped, `no-new-privileges`, user 65534. |
| `subprocess` | Local Python process. Needs `PYINTERVIEWBOT_ALLOW_UNSAFE_LOCAL_RUNNER=1`; for development only. |

The child process never receives expected values; results are compared in
the parent. SQL runs in an in-memory SQLite database. An authorizer allows
only reads, and a progress handler enforces the time limit.

Each task allows 10 submissions. Every run records evidence on the task's
node with `graded_by = "code_tests"` and confidence `high`:

| Tests passed | Status | Score |
|---|---|---|
| all | confirmed | 4 |
| ≥ 75% | confirmed | 3 |
| ≥ 50% | weak | 2 |
| less | weak | 1 |

Tests measure correctness only. A reviewer judges code quality from the
stored submission (`GET /sessions/{id}/coding`).

## Integrity signals

- **Browser events** are stored only after the candidate opts in
  (`POST /candidate/sessions/{id}/consent`). Before that, events are refused
  with 409. The client sends tab visibility, focus, paste sizes (never paste
  contents), multiple displays and leaving full screen. No camera, screen,
  keystroke or clipboard capture happens. Each session can store up to 1,000
  events.
- **Identity** is checked by an external provider. `POST /sessions/{id}/identity`
  records its outcome (`verified`, `failed`, `pending`) and reference. No
  biometrics run in this service.
- **Shared answers**: a candidate answer of 25 words or more is flagged when
  its 5-word shingles overlap another answer from the same tenant by a
  Jaccard similarity of 0.6 or more.

- **Device reuse**: when the candidate consents to monitoring, a keyed hash
  of their network address and browser is stored (the raw address is not).
  If the same device was used for a *different* candidate in the same tenant
  within 30 days (both sessions linked to different ATS candidate ids), a
  medium `shared_device` signal is raised; this is a common pattern in proxy
  interviewing. Reuse without different candidate ids is a low
  `repeat_device` signal (a retake or a shared computer). Behind a reverse
  proxy, set `PYINTERVIEWBOT_TRUST_FORWARDED_FOR=1` so the client address is
  read from `X-Forwarded-For`.

`GET /sessions/{id}/integrity` and the report list each signal with its
severity and the events behind it. There is deliberately no "AI-written
answer" detector, and no inference from accent, tone or appearance.

## Built-in identity verification

With `PYINTERVIEWBOT_IDV_PROVIDER=veriff` plus `VERIFF_API_KEY`,
`VERIFF_SHARED_SECRET` and `VERIFF_BASE_URL` (the API host from the
provider's portal; there is no default because the provider changes hosts):

1. `POST /sessions/{id}/identity/verification` (recruiter) creates a
   verification session at the provider and returns its link. The recruiter
   view has a **Request ID verification** button.
2. The candidate sees the link after the interview
   (`GET /candidate/sessions/{id}/identity`) and completes the document and
   selfie check on the provider's site.
3. The provider posts its decision to `POST /integrations/identity/veriff`.
   The `X-HMAC-SIGNATURE` header (hex HMAC-SHA256 of the raw body) is checked
   against the shared secret; forged or unsigned calls get 401.

Decisions map to `verified` (approved), `failed` (declined), `pending`
(review, resubmission requested) and `incomplete` (expired, abandoned). Only
the decision and its numeric code are stored: no names, document numbers,
dates of birth or images. A failed check is a high-severity integrity signal
for a person to review, never an automatic rejection.

## Fairness monitoring

After the interview the candidate may fill in an optional self-identification
form (`POST /candidate/sessions/{id}/self-id`; gender, ethnicity, age band,
disability, veteran status, each with "prefer not to say"). The answers are
stored in their own table, are never shown to the interviewer, the grader or a
reviewer, and never appear in reports, exports or webhooks.

`GET /analytics/fairness?dimension=gender[&template_id=...]` (owner or
approver role) reports, for completed interviews:

| Field | Meaning |
|---|---|
| `selection_rate` | share of the group a person moved to `advanced` or `hired` |
| `impact_ratio` | the group's selection rate ÷ the highest group's; below 0.8 (the "four-fifths" level) adds a warning |
| `mean_score`, `score_gap` | mean of latest rubric scores, and the gap to the highest group, to check the grader itself |
| `undisclosed`, `suppressed_groups` | candidates who did not answer, and groups under 5 people (hidden so no one can be singled out) |

These are monitoring signals, not findings of discrimination; small samples
are noisy. Pair them with the grader's counterfactual check
(`docs/SCORING.md`).

## Pipeline stages

`GET/PUT /sessions/{id}/stage`. The system sets only `in_progress` and
`completed`. Decision stages (`under_review`, `advanced`, `on_hold`, `hired`,
`rejected`, `withdrawn`) are set by a person, and every move is checked
against the allowed transitions and stored with actor, note and time.
`PUT /sessions/{id}/ats-link` stores the ATS system and candidate or
application ids, which webhook payloads then carry.

## Webhooks

`POST /webhooks` subscribes an HTTPS URL to the events `session.started`,
`session.completed`, `review.recorded`, `candidate.stage_changed`,
`assessment.submitted` and `integrity.identity_recorded`. The response
includes the signing secret once.

Each delivery is signed with:

```
X-PyInterviewBot-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256 of "t.body">
```

Deliveries go into an outbox and are retried with exponential backoff, up to
6 attempts. Target URLs must be HTTPS and resolve to public addresses, unless
`PYINTERVIEWBOT_ALLOW_INSECURE_WEBHOOKS=1` is set for local testing.
`PYINTERVIEWBOT_WEBHOOK_DISPATCH=auto` (the default) sends every
`PYINTERVIEWBOT_WEBHOOK_INTERVAL_S` seconds (30 by default). With `manual`, an
owner calls `POST /webhooks/deliveries/dispatch`.

## ATS connectors

Beyond generic webhooks, two ATS products have native connectors that add a
note to the candidate's record when the session is linked to them
(`PUT /sessions/{id}/ats-link` with `system` `greenhouse` or `lever`):

| ATS | Auth | Note endpoint | ATS link fields |
|---|---|---|---|
| Greenhouse (Harvest v3; v1/v2 were retired on 31 August 2026) | OAuth client credentials at `auth.greenhouse.io/token`, acting user as `sub` | `POST /v3/notes` (`note_type` `NOTE`) | `candidate_id` (numeric), optional `application_id` |
| Lever | API key, HTTP Basic | `POST /v1/opportunities/{id}/notes`, optional `perform_as` | `application_id` = opportunity id |

Configure per tenant with `PYINTERVIEWBOT_ATS_CONNECTIONS`, a JSON object
keyed by tenant subject or `"*"`:

```json
{"*": {"greenhouse": {"client_id": "...", "client_secret": "...", "user_id": "123", "visibility": "private"},
       "lever": {"api_key": "...", "perform_as": "user-uid"}}}
```

or single-tenant variables (`GREENHOUSE_CLIENT_ID`, `GREENHOUSE_CLIENT_SECRET`,
`GREENHOUSE_USER_ID`, `LEVER_API_KEY`, `LEVER_PERFORM_AS`). Set
`PYINTERVIEWBOT_REPORT_URL`, e.g. `https://hiring.example.com/recruiter?session={session_id}`,
to link each note to the report.

Notes are written on interview completion, reviewer decisions, stage
changes, code submissions and identity results. They contain the event, stage,
summary numbers and the report link, never transcript text, code, integrity
detail or self-ID data. Connectors write notes only: they never move or reject
a candidate in the ATS. Jobs use an outbox with retries (up to 6 attempts);
bad ids or rejected requests fail permanently. `GET /ats/sync-jobs` shows each
job's status; owners can run `POST /ats/sync-jobs/dispatch`. The connectors
are tested against the documented APIs with mocked responses; they have not
been run against live accounts.

## Resume screening and JD drafts

- `POST /screening/resume` compares a resume with a list of must-have skills.
  It returns what was matched, what was not found, a suggested template, and
  claims worth probing in the interview. It returns no score, and it is not a
  filter.
- `POST /templates/drafts/from-jd` builds a template from a job description:
  one rubric node per detected skill (up to 4), a question bank, and matching
  coding tasks. It saves the template as a workflow draft. Detection is
  deterministic keyword matching. The draft must pass the mandatory workflow
  suites and get human approval before deployment, and it cannot reuse a
  built-in template id.

## Not built

- Live pair-coding, a whiteboard, or LLM code-quality review.
- Video interviews.
- Connectors for ATS products other than Greenhouse and Lever (use webhooks),
  and syncing stages back into the ATS.
- In-house biometrics (face or voice matching, liveness, deepfake detection).
  Identity checks are delegated to a specialist provider by design.
- Localized interviewer voices. ASR language selection exists; TTS is
  English.
