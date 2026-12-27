# Changelog

All notable changes to this project are documented here. Format follows
[Keep a Changelog](https://keepachangelog.com/en/1.0.0/). This project is
pre-1.0 and does not yet follow Semantic Versioning strictly.

## [Unreleased]

## [0.1.6] - 2026-12-27

### Changed

- Package metadata links to the GitHub repository.


## [0.1.5] - 2026-12-20

The first PyPI release since 0.1.3; it includes 0.1.4, which was not published
there. The PyPI package is the Python ai-service only. The gateway, the Teams
adapter and the scripts come from this repository.

### Added (Microsoft Teams, simulated tests only)

- `teams-adapter`: schedule, move and cancel Teams interviews, remind and message
  candidates, hold text interviews in a bot chat, and read transcripts and
  attendance after a meeting. Not validated against a real tenant; see
  `docs/TEAMS.md`.
- Observed interviews: ai-service grades the transcript of a meeting that people
  held. Citations give the meeting time of each quote, and reports flag missing
  parts and uncertain speakers. New routes `POST /channels/{channel}/transcripts`,
  `POST /channels/{channel}/transcripts/status` and
  `GET`/`PUT /sessions/{id}/speakers`.
- Teams setup: `scripts/teams_setup.ps1` prepares a tenant (not yet run),
  `scripts/teams_app_package.py` builds the bot's Teams app, and `teams-check`
  tests a connection against the real tenant.
- `MeetingMediaTransport`, a contract for live participation. No provider
  implements it; Teams is blocked on Microsoft's .NET media library.

### Fixed

- Deleting a session that has interview metadata no longer fails.
- Scheduled calendar events no longer fail when Twilio is not configured.
- The capability tables no longer claim that Teams can join meetings.

### Security

- Updated `quinn-proto`, `quinn-udp`, `serde_json` and `url` to releases that fix
  published advisories, `rustix` to 1.1.6, and `serde` from a yanked release.


## [0.1.4] - 2026-12-10

### Added (grounded scoring, fairness, identity and ATS connectors)

- Every score now cites the candidate's exact words. The server checks each
  quote against the answer; a quote the candidate did not say lowers the
  score's confidence and raises a `grader_quote_not_in_answer` flag. Reports
  add `quote_verified` and `citation_check` (migration `006_evidence_quotes`).
- Fairness monitoring: optional candidate self-ID, stored apart from all
  evaluation data, and `GET /analytics/fairness` with selection rates,
  four-fifths impact ratios and score gaps (groups under 5 suppressed).
- `evaluation --counterfactual` checks that scores do not change when only a
  name or pronouns change, and that different names score the same. The
  candidate's name is removed before grading (a leading self-introduction,
  and the known name wherever it appears), which took the local grader from
  93.9% to 100% on this check.
- Device-reuse integrity signal (consent-gated, keyed hashes only) for the
  same device appearing for different candidates.
- Built-in identity verification through an external provider, with a
  signature-checked decision webhook; new `incomplete` identity status.
- Native Greenhouse (Harvest v3) and Lever note connectors with an outbox and
  retries.
- Candidate client: identity-check link and optional self-ID form after the
  interview. Recruiter view: cited exact quotes and a Request ID verification
  button.

### Added (assessments, integrity and recruiting workflow)

- Coding exercises: Python and SQL tasks on `backend_engineer` and
  `data_engineer` with visible and hidden tests. Submissions run in a
  sandboxed runner (`PYINTERVIEWBOT_CODE_RUNNER=docker|subprocess`, disabled by
  default) and record rubric evidence with `graded_by = "code_tests"`.
- A per-session candidate token (`X-Candidate-Token`), returned by
  `POST /sessions` and forwarded by the gateway, scopes candidate calls
  (consent, integrity events, code submissions) away from recruiter data.
- Integrity signals: consent-gated browser events (tab switches, large pastes,
  extra displays, leaving full screen), identity-check records from an
  external provider, and shared-answer detection across a tenant's sessions.
  Signals cite their events and are for human review only.
- Pipeline stages with validated transitions and history; only a person can
  set decision stages. ATS identifiers can be linked to a session.
- Signed outbound webhooks (`X-PyInterviewBot-Signature`) with an outbox,
  retries with backoff, and SSRF checks on target URLs.
- `POST /screening/resume` lists matched and missing must-haves and the claims
  worth probing, without a score; `POST /templates/drafts/from-jd` drafts a
  workflow template from a job description.
- Candidate client: optional monitoring consent, coding panel. Recruiter view:
  competency scores, coding results, integrity summary, stage selector.

### Changed

- The Ollama grader runs at temperature 0 and with thinking off
  (`OLLAMA_THINK`), and an empty model reply is an error rather than a blank
  decision.

### Added (independent scoring and turn policy)

- Answers are graded by a separate rubric call (`scoring.py`) that runs
  concurrently with the interviewer; the interviewer no longer grades.
  `PYINTERVIEWBOT_SCORING_MODE=inline` keeps the old single-call behaviour.
- Anchored 0-4 scores, per-node confidence, missing-information notes,
  `graded_by` and `grader_model` on every evidence row (migration
  `005_evidence_scoring`).
- `next_action` is now executed (`turn_policy.py`): follow-ups are capped per
  thread, repeated questions are replaced, and every decision is stored in
  `turn_actions` with its parent question and override reason.
- Reports add per-question scores, grading-method counts, the questions that
  produced each citation, and `answer_not_scored` / `demo_resume_claim` red
  flags. Markdown, HTML and CSV exports show scores.
- `POST /sessions` accepts `resume_text` or `resume_claim`, so the opening
  claim comes from the candidate rather than the built-in demo claim;
  `resume_seed: false` opens without a claim.
- `PYINTERVIEWBOT_ASR_LANGUAGE` and `?language=` on `/asr/transcribe`;
  English-only Whisper models reject other languages with a 400.
- Scoring evaluation harness (`python -m pyinterviewbot_ai.evaluation`) with a
  synthetic-labelled bootstrap dataset in `ai-service/evals/`.

See [`docs/SCORING.md`](docs/SCORING.md).

### Changed (Voxora default LLM provider)

- The LLM provider now defaults to `voxora` when Voxora env
  (`VOXORA_BASE_URL` + `VOXORA_API_KEY`) is configured — Voxora Studio is the
  ecosystem dependency that owns model routing and billing. When Voxora is
  not configured, the default falls back to `local` (Ollama) with a recorded
  WARNING, so standalone deployments keep working unchanged. Explicit
  `PYINTERVIEWBOT_LLM_PROVIDER` selection always wins; unknown values still
  fail closed. ASR/TTS defaults remain `local`. The production binding
  resolves the same conditional default.

### Changed (Voxora ecosystem redirect)

- LLM decisions now route through Voxora Studio (`POST /api/v1/ai/decide`)
  via the new `PYINTERVIEWBOT_LLM_PROVIDER=voxora`; Voxora owns OpenRouter
  connectivity, model routing, and usage billing. See `docs/migration.md`.
- Removed `providers/openrouter.py` and its tests after the replacement was
  contract-tested; `openrouter` provider selection now fails closed with a
  migration pointer, and ASR/TTS provider choices are `local`/`mock` only
  (speech happens inside Voxora voice sessions).
- Added `voxora_client.py` + `tests/test_voxora_client.py` pinning the
  ADR `voice-sessions` and `ai/decide` payload shapes.

### Fixed

- `pyinterviewbot-ai --help` prints usage instead of starting the server. The command takes `--host`, `--port` and `--version`; the defaults stay 127.0.0.1:8000.
- The repo root builds the `pyinterviewbot-ai` package from `ai-service/src`, so `pip install git+https://github.com/Mullassery/PyInterviewBot` and `uv add git+…` install the service. Before, the root built an empty placeholder package that failed. CI checks that the root copy matches `ai-service/pyproject.toml`.

## [0.1.3] - 2026-10-28

### Added (tenant isolation)

- Tenant identity is the `subject` of an `X-API-Key` from
  `PYINTERVIEWBOT_PRINCIPALS`; `admin` principals may cross tenants. The legacy
  `PYINTERVIEWBOT_API_KEY` identity is rejected with `403` on session, channel,
  and compliance routes.
- Session rows, channel mappings/events, and compliance policy are keyed by
  owner/tenant. Cross-tenant session and workflow IDs return `404`; a valid
  session token cannot widen access.
- `POST /sessions` and channel starts record `session.start` audit events in the
  same transaction as the session row, including tenant, source, and workflow
  provenance but no claim/transcript text. Denied foreign-workflow starts are
  audited too.
- Workflow resolution checks ownership before status/deployment checks, and
  workflow CRUD/audit/deployment/rollback checks ownership before role checks.
- Migrations backfill routed sessions from their workflow owner and remaining
  sessions/channel rows from `PYINTERVIEWBOT_LEGACY_SESSION_OWNER`, then
  `PYINTERVIEWBOT_API_KEY_SUBJECT`, then the loopback/legacy identity. Global
  compliance policy is copied to the legacy owner and every existing session
  owner. Migrations are idempotent.
- The recruiter view prompts for a tenant principal key on `401`/`403`, stores
  it in `sessionStorage`, and never embeds it in the build.
- Documented the tenant boundary, gateway single-tenant constraint, audit
  coverage, migration caveat, and residual risks in `README.md`, `SECURITY.md`,
  `docs/SECURITY_MODEL.md`, `docs/ARCHITECTURE.md`, `docs/WORKFLOWS.md`, and
  `docs/SECURITY_AUDIT.md`.
- Full ai-service suite is now 145 passed; tenant isolation adds cross-tenant
  session/workflow, channel, compliance, audit, and migration coverage.

### Documentation

- Added the enterprise tenant IAM/RBAC design covering per-tenant OIDC, SAML
  2.0, SCIM 2.0, group-to-role mapping, server-side browser sessions, and an
  admin console. It is designed but not implemented.

### Packaging

- `pyinterviewbot-ai` 0.1.3 published to PyPI (manual `uv publish`; no automated
  release workflow exists).

### Added (workflow artifacts)

- Owner-scoped `/workflows` API with principal/role authorization (`owner`,
  `author`, `approver`, `deployer`, `admin`) and legacy/loopback identities.
- Immutable workflow versions with strict schema v1, pinned template snapshots,
  canonical JSON, and SHA-256 content identity.
- Fixed mock sandbox binding, mandatory deterministic suites (`schema_hash`,
  `template_pinning`, `security_policy`, `sandbox_isolation`,
  `mock_interview`), and a separate assigned-approver step.
- Exact-hash production promotion with dry-run eligibility, durable deployment
  history, failed-promotion rows that preserve the last good deployment,
  binding-fingerprint rollback checks, and append-only workflow audit events.
- Hardened template pinning, operation-scoped idempotency, failed-promotion
  replay, provider validation, artifact-hash verification on read, workflow API
  error mapping, single-active-deployment enforcement, and schema migrations.
- Added AI-service audit events for review, deletion, and report-export actions.
- Replaced dynamic SQL identifier interpolation with fixed statements and
  allowlisted values; fixed the interview-metadata insert placeholder mismatch
  and removed a duplicate reader.
- 41 new Python tests at the workflow-artifact stage. New workflow files pass
  Ruff; 27 pre-existing repository-wide Ruff violations remain.
- Documented the lifecycle, API, configuration, and security model in
  [`docs/WORKFLOWS.md`](docs/WORKFLOWS.md).

### Added (live workflow routing)

- Optional `workflow_id` on direct and channel session creation. Supplied IDs
  resolve to an active production deployment and are pinned on the session;
  omitted IDs preserve the legacy `template_id` path.
- Session rows persist workflow ID, version, content hash, deployment ID, and
  template snapshot. Agent turns, reports, report exports, priorities, and
  evidence review use the shared pinned-snapshot resolver.
- Routing fails closed on unknown/disabled workflows, missing active
  deployments, missing or changed production bindings, missing versions, and
  deployment/content-hash mismatches.
- In-flight sessions keep their original pin across promotion, rollback,
  disablement, and built-in template changes.
- Gateway forwards optional `PYINTERVIEWBOT_WORKFLOW_ID` on direct and channel
  starts.
- 26 new routing tests; full ai-service suite is now 125 passed. Rust workspace
  tests pass and clippy is clean.
- Reran the security audit: no high/medium source findings, earlier SQL
  findings not reproducible, and refreshed `certifi`/`filelock` to clear five
  dependency advisories.

### Changed (dependency policy)

- Documented that Git-sourced dependencies must be forked into the project
  owner's account and pinned to a commit before use; prefer vendoring when the
  fork is not project-controlled. Existing registry dependencies remain pinned
  by their lockfiles. The current build has no Git-URL dependencies.

### Added (2026-10-25)

- Provider-neutral speech/language contracts and registry (`providers/`) with
  `local` and deterministic `mock` implementations. Unknown providers fail closed.
- Self-hosted Rust `voice-runtime/` crate: provider contracts, session
  lifecycle, sequenced events, bounded audio/text, cancellation, capacity,
  idle timeout sweeping, deterministic mock provider, native speech-studio core
  (WAV/PCM, resampling, speech engine contracts), managed-call workflow
  (server-side call API, Bearer/HMAC webhook verification, idempotent event
  normalization), and unit tests.
- Gateway integration for the native runtime at `/native/voice/*` and the
  optional `/native/managed-call/*` workflow, sharing gateway authentication.
- Native studio audio processing (RMS, silence trim, peak normalize,
  concatenate, chunking) and explicit in-memory recording/export/deletion
  endpoints with size bounds.
- Versioned interview templates (`rag_architect`, `backend_engineer`,
  `data_engineer`) with persisted `sessions.template_id` and in-place SQLite
  migration.
- Evidence-linked reports at `GET /sessions/{id}/report` and append-only human
  review at `POST /sessions/{id}/review`; citations flag model notes as
  inference and reports require human review.
- Deterministic Python interview-flow/provider tests that run offline in CI.
- Gateway `AI_SERVICE_API_KEY`/`PYINTERVIEWBOT_API_KEY` forwarding,
  `PYINTERVIEWBOT_TEMPLATE`, configurable VAD silence
  (`GATEWAY_VAD_SILENCE_MS`), per-turn audio caps
  (`GATEWAY_MAX_UTTERANCE_BYTES`), WebSocket frame/message limits, and `/ready`.
- `/asr/transcribe` payload cap (`PYINTERVIEWBOT_MAX_AUDIO_BYTES`, 413 on
  overflow), plus `/providers` and `/templates` discovery endpoints.

### Added (Twilio messaging API)

- `POST /twilio/messages` for SMS and WhatsApp sends through the Twilio
  Messaging API, with server-side Basic auth, optional sender/media URL, and
  status callback.
- `POST /twilio/calls` alias for call creation.
- Signed `/channels/twilio/message-status` callback.
- Scheduler `twilio_message` action.
- Locally mock-tested SMS, WhatsApp, and call requests.

### Added (recruiter priorities, behavioral interviews, compliance policy)

- Behavioral/STAR interview template with ownership, collaboration, conflict,
  failure-learning, and ambiguity evidence nodes.
- Recruiter-defined per-node priorities and weights, persisted per session and
  reflected in priority-weighted coverage, gaps, and exports.
- Explicit evidence-linked red flags for missing/weak/contradicted must-have
  evidence, human review rejections, and incomplete/no-evidence sessions.
- Editable, authenticated compliance policy (`GET/PUT /compliance/policy`,
  `POST /compliance/policy/reset`) with regex validation.
- Agent replaces non-compliant generated questions with safe template fallbacks.
- Personality/MBTI inference is deliberately excluded from hiring evaluation.

### Added (OpenRouter LLM provider)

- Optional `openrouter` LLM provider using the OpenAI-compatible
  `/chat/completions` API with explicit `OPENROUTER_MODEL` selection.
- Retry/backoff for retryable failures, JSON extraction/validation, and
  normalized provider errors.
- Server-side API key handling and model/capability reporting through
  `/providers`.
- Model ids are arbitrary OpenRouter ids (not OpenAI-specific); models that reject
  `response_format` fall back once to prompt-constrained JSON.
- Contract tests cover non-OpenAI model ids, request shape, auth, retries,
  invalid JSON, health, format fallback, and registry selection.
- Non-conforming action names from non-OpenAI models are normalized.
- Added OpenRouter speech providers using the same key:
  `/audio/transcriptions` (STT) and `/audio/speech` (TTS), with explicit
  `OPENROUTER_STT_MODEL`/`OPENROUTER_TTS_MODEL` and optional voice/sample-rate
  configuration.
- A live free-model OpenRouter LLM request succeeded; speech models and
  production model/region validation remain pending.

### Added (report generation and audit trail)

- Deterministic report renderers for Markdown, HTML, CSV, and JSON over the
  evidence-linked report.
- `GET /sessions/{id}/report/export?format=markdown|html|csv|json` with
  attachment headers and `no-store` caching; HTML escapes candidate/model text.
- Durable gateway audit trail (`GET /audit`) for schedule, reminder, calendar,
  Twilio message/call, and webhook authentication events.
- Python tests cover markdown/HTML/CSV/JSON exports and XSS escaping.

### Added (interview reminders)

- `POST /reminders` creates idempotent WhatsApp/SMS/voice reminders at
  configurable offsets before an interview.
- Reminder actions are durable scheduler entries with bounded retries and
  cancellation.
- Past offsets are skipped; duplicate requests return the existing schedule IDs.
- Live Twilio reminder delivery remains unverified.

### Added (calendar integrations)

- Provider-neutral calendar layer with Google Calendar and Microsoft Graph
  Outlook event creation.
- Google Meet conference requests and Teams online-meeting requests.
- Static token and refresh-token OAuth support with cached tokens.
- `POST /calendars/events`, `GET /calendars/providers`, and scheduler
  `calendar_event` action.
- Live Google/Microsoft validation remains pending.

### Added (scheduled outbound actions)

- Durable SQLite scheduler for delayed WhatsApp messages and Twilio calls.
- Admin API: create/list/cancel schedules, idempotency keys, bounded exponential
  retries, stale-dispatch recovery, and background worker.
- Gateway dispatch uses the Twilio adapter; configuration via
  `SCHEDULER_DB_PATH`, `SCHEDULER_INTERVAL_SECONDS`, and `TWILIO_WHATSAPP_FROM`.

### Added (Phase 9 WhatsApp)

- Signed WhatsApp inbound text webhook and delivery/read status callback.
- TwiML replies through the channel-neutral interview API with first-message
  opening question and idempotent follow-up turns.
- WhatsApp voice-note intake: Twilio-host/HTTPS allowlist, Basic-auth media
  download, 10 MiB cap, and `/asr/transcribe-media`.
- Locally signed webhook smoke tests, including SSRF rejection.
- WhatsApp Business approval, templates/messaging windows, outbound API messages,
  status persistence, and live calling remain pending.

### Added (Phase 8 Twilio voice)

- Twilio Programmable Voice adapter: HMAC-SHA1 signature verification, signed
  inbound/turn/status webhooks, TwiML `<Say>`/`<Gather>` interview loop,
  deterministic idempotency keys, and authenticated outbound call creation.
- Local signed-webhook smoke test against the mock interview engine.
- Twilio Media Streams WebSocket: tokenized TwiML `<Connect><Stream>`, μ-law/PCM
  codecs, 8k/16k resampling, VAD turn detection, transcription, interview turn
  advancement, and μ-law TTS playback.
- Media Streams barge-in sends a Twilio `clear` event and preserves captured
  speech; playback uses 20ms μ-law frames.
- Live-account validation and provider media-limit/backpressure testing remain
  pending.

### Added (Phase 7 channel domain)

- Rust `interview-domain` crate: channel/event/state contracts, illegal
  transition rejection, bounded deduplication, and cross-channel tests.
- Durable SQLite `channel_sessions` and `channel_events` tables with deletion
  cleanup.
- Authenticated channel-neutral API for session mapping and idempotent messages
  (`POST /channels/{channel}/sessions`, `POST /channels/{channel}/messages`).
- Cross-channel contract test proving equivalent answers produce the same report
  structure.

### Added (Phase 4 neural engine)

- Optional real local neural engine behind the `local-neural` feature:
  sherpa-onnx VITS/Piper TTS and Whisper ASR, operator-supplied model paths,
  CPU default, engine registration/health, and a real TTS→ASR smoke example.
- Gateway feature wiring for `VOICE_ENGINE=neural` with safe mock fallback.

### Added (Phase 4 continuation)

- Chunked TTS delivery at `/native/voice/sessions/{id}/speak/stream`.
- Engine catalogue and health discovery at `/native/voice/engines`.
- Managed-call exponential-backoff retries for retryable transport failures
  (`MANAGED_CALL_MAX_RETRIES`, `MANAGED_CALL_RETRY_BASE_MS`).

### Security (dependency remediation)

- Updated npm `vite` to `^8.3.5` and lockfile resolution of
  `source-map-js` to 1.2.2, clearing all npm advisories.
- Updated Rust `rustls` 0.23.46, `rustls-webpki` 0.103.16,
  `webpki-root-certs` 1.0.10, `tokio` 1.54.1, and `yoke-derive` 0.8.4.
- `cargo audit`, `npm audit`, and `pip-audit` now report no known
  vulnerabilities.

### Security (2026-10-25, hardening increment)

- Per-session tokens: `POST /sessions` returns a token, only its hash is
  stored, the gateway forwards it on turns, and
  `PYINTERVIEWBOT_REQUIRE_SESSION_TOKEN=1` enforces it.
- Bounded in-process sliding-window rate limiting for ai-service, keyed by API
  key or client IP (`PYINTERVIEWBOT_RATE_LIMIT`,
  `PYINTERVIEWBOT_RATE_WINDOW_SECONDS`).

### Changed (2026-10-25)

- Removed external trademarked/upstream product names and adapter paths from
  code, configuration, tests, and documentation. Both workflows are implemented
  natively in Rust and exposed through the gateway.

### Documentation (2026-10-25)

- Added `docs/internal/BASELINE_AUDIT.md`, `docs/CAPABILITY_MATRIX.md`,
  `docs/SECURITY_MODEL.md`, `docs/LICENCES.md`, and ADRs 0002–0004. Corrected
  stale auth/tests claims in `README.md` and `SECURITY.md`.

### Security

- Fixed unbounded HTTP client in the gateway's `AiClient`
  (`ai_client.rs:65`): `reqwest::Client::new()` had no timeout, so an
  ai-service hang could block the session's `tokio::select!` loop
  forever instead of reaching `speak_recovery()`. Now built via
  `Client::builder().timeout(Duration::from_secs(20)).build()`. Added a
  targeted test (`ai_client::tests::request_times_out_instead_of_hanging_forever`)
  that proves a request against an unresponsive server errors out with a
  timeout instead of hanging.

### Added

- API authentication for the ai-service (`PYINTERVIEWBOT_API_KEY`, `X-API-Key`
  or `Authorization: Bearer`) and the gateway (`GATEWAY_API_KEY`). When no key
  is configured, only loopback clients are accepted so a network-exposed
  deployment fails closed; `/health` stays unauthenticated.
- `DELETE /sessions/{id}` to remove a session and its transcript/evidence rows
  for retention requests.
- Deterministic, offline resume/JD parsing and grounded rubric generation
  (`pyinterviewbot_ai.documents`, `POST /documents/parse`); optional PDF via
  `pypdf`.
- OSS project scaffolding: `CONTRIBUTING.md`, `SECURITY.md`,
  `CODE_OF_CONDUCT.md`, `CHANGELOG.md`, `.github/dependabot.yml`,
  `.github/ISSUE_TEMPLATE/`, `.github/pull_request_template.md`.

### Documentation

- `docs/internal/ROADMAP_HONEST.md` updated with a security review (CORS wildcard on
  `ai-service`, no HTTP client timeout in the gateway's `AiClient`, no
  `pip-audit` coverage) and confirmation that `cargo test` (19/19),
  `cargo clippy`, `cargo fmt --check`, `cargo audit`, `ruff check`,
  `npm audit`, `tsc --noEmit`, `npm run build`, and the real
  `e2e_ws_test.py` end-to-end pipeline test were all independently
  re-run and passed as part of this pass.

## [0.1.1] - 2026-09-22

### Security

- Fixed wildcard CORS on `ai-service` (`main.py:33`): `allow_origins`
  is now a configurable allowlist (`ALLOWED_ORIGINS` env var,
  comma-separated), defaulting to the candidate-client's actual Vite dev
  server origins (`http://localhost:5173`, `http://127.0.0.1:5173`)
  instead of `"*"`. Verified with a `TestClient` CORS preflight: the
  candidate-client's origin gets `Access-Control-Allow-Origin` back, an
  arbitrary origin is rejected (400, no CORS header).
- `pyinterviewbot-ai` 0.1.1 published to PyPI (manual `twine upload`; no
  automated release workflow exists).

## [0.1.0] - 2026-09-19

### Added

- Initial MVP: voice-first AI interview platform — Rust `gateway`
  (WebSocket audio transport, VAD/barge-in, deterministic session state
  machine, 19 unit tests), Python `ai-service` (faster-whisper ASR,
  Ollama-driven adaptive interview agent, Piper TTS, SQLite persistence),
  and a Vite/TypeScript `candidate-client` (candidate voice UI +
  `/recruiter` view).
- `ai-service/scripts/e2e_ws_test.py`: a real end-to-end integration test
  that drives the actual gateway WebSocket protocol with real synthesized
  audio against real local models (no mocks).
- `pyinterviewbot-ai` 0.1.0 published to PyPI (manual `twine upload`; no
  automated release workflow exists).
- CI pipeline (`.github/workflows/ci.yml`) covering gateway
  (`cargo fmt --check`, `cargo clippy -D warnings`, `cargo test`),
  ai-service (`uv sync`, `ruff check`, an import sanity check), and
  candidate-client (`tsc --noEmit`, `npm run build`).
- `docs/internal/ROADMAP_HONEST.md`: disclosure of what's verified working, built-but-
  untested, and not built at all.

### Fixed

- `ai-service` sdist was missing `LICENSE`, breaking the PyPI publish.
- Two real timing bugs found via the e2e integration test, documented in
  `docs/ARCHITECTURE.md`: `listen_for_turn` never transitioning
  `Listening → CandidateSpeaking` on VAD's `SpeechStarted` event, and
  `speak()` returning `Finished` before TTS playback had actually finished
  (Piper synthesizes faster than real time).

[Unreleased]: ../PyInterviewBot/commits/main
[0.1.3]: ../PyInterviewBot/commits/main
[0.1.1]: ../PyInterviewBot/compare/49018ce...4ab3ffe
[0.1.0]: ../PyInterviewBot/commits/49018ce
