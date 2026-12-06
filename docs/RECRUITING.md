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

`GET /sessions/{id}/integrity` and the report list each signal with its
severity and the events behind it. There is deliberately no "AI-written
answer" detector, and no inference from accent, tone or appearance.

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
- Connectors for specific ATS products. Integrate through webhooks and ATS
  links.
- Localized interviewer voices. ASR language selection exists; TTS is
  English.
