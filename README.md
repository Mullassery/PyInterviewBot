# PyInterviewBot

<!-- badges:start -->
[![PyPI Version](https://img.shields.io/pypi/v/pyinterviewbot-ai?logo=pypi&logoColor=white)](https://pypi.org/project/pyinterviewbot-ai/)
[![PyPI Downloads](https://img.shields.io/pypi/dm/pyinterviewbot-ai?label=downloads%2Fmonth&logo=pypi&logoColor=white)](https://pypistats.org/packages/pyinterviewbot-ai)
[![Python Versions](https://img.shields.io/badge/python-3.11%2B-blue?logo=python&logoColor=white)](https://pypi.org/project/pyinterviewbot-ai/)
[![License](https://img.shields.io/github/license/Mullassery/PyInterviewBot)](https://github.com/Mullassery/PyInterviewBot/blob/main/LICENSE)

[![CI](https://github.com/Mullassery/PyInterviewBot/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Mullassery/PyInterviewBot/actions/workflows/ci.yml)

[![GitHub Stars](https://img.shields.io/github/stars/Mullassery/PyInterviewBot?style=social)](https://github.com/Mullassery/PyInterviewBot/stargazers)
[![GitHub Forks](https://img.shields.io/github/forks/Mullassery/PyInterviewBot?style=social)](https://github.com/Mullassery/PyInterviewBot/forks)
[![Last Commit](https://img.shields.io/github/last-commit/Mullassery/PyInterviewBot)](https://github.com/Mullassery/PyInterviewBot/commits/main)
[![Open Issues](https://img.shields.io/github/issues/Mullassery/PyInterviewBot)](https://github.com/Mullassery/PyInterviewBot/issues)
<!-- badges:end -->

A voice-first AI talent-assessment platform: the candidate hears a question, answers by voice, and experiences a conversation. Behind the scenes the system transcribes, extracts evidence, and adapts.

## What it is

PyInterviewBot is a voice-first AI interview platform built from a Rust
WebSocket/voice gateway, a shared Rust channel/interview domain, a Python
ASR/LLM/TTS orchestration and evidence engine, and a TypeScript
candidate/recruiter client. The candidate hears a question, answers by voice, and
never sees a transcript, a score, or anything about how they're being evaluated — they
experience a conversation. Behind that, the system silently transcribes, extracts evidence,
updates a competency graph, and decides how to adaptively probe deeper.

```
Traditional AI interviewer:  Ask → Answer → Score
This platform:                Listen → Understand → Probe → Verify → Assess
```

## Features / Highlights

- **Voice-first candidate experience.** Mic capture, playback, and a deliberately blank
  "listening…" screen; no transcript or score is ever surfaced to the candidate.
- **Recruiter view** (`/recruiter`) where the transcript and evidence graph are actually
  visible as the interview runs.
- **Rust real-time gateway** (`gateway/`): WebSocket audio transport, voice-activity
  detection, barge-in, and a deterministic, unit-tested session state machine that never
  depends on LLM latency for correctness.
- **Local, open-source models by default** (`ai-service/`): [faster-whisper](https://github.com/SYSTRAN/faster-whisper)
  for speech recognition, [Ollama](https://ollama.com) (`qwen2.5:7b-instruct`) for the
  interview agent, and [Piper](https://github.com/OHF-Voice/piper1-gpl) for text-to-speech.
  No API keys; nothing leaves your machine.
- **Provider-neutral speech interfaces.** ASR/TTS/LLM are selected by environment
  (`local` or `mock`) behind narrow contracts. Interview state and evidence stay in
  PyInterviewBot; a provider is never the source of truth.
- **Self-hosted Rust voice runtime** (`voice-runtime/`): session lifecycle, sequenced
  normalized events, bounded audio, cancellation, idle timeouts, capacity limits, a
  deterministic mock provider, and an optional real local neural ASR/TTS path
  (`sherpa-onnx` + operator-supplied models), all in Rust with tests.
- **Deterministic mock mode.** `PYINTERVIEWBOT_PROVIDER=mock` runs a complete interview,
  report, and review flow with no models, network, or paid API. CI uses this path.
- **Templates and evidence-linked reports.** Role-specific technical and behavioral
  templates define explicit competencies, question banks, and turn limits.
  `GET /sessions/{id}/report` links every rubric node to transcript quotes, flags
  model notes as inference, exposes uncertainty, priority gaps, and red flags, and
  requires human review.
- **Recruiter priorities.** Recruiters can set per-node priority levels
  (`must_have`, `important`, `nice_to_have`) and weights; reports and exports show
  priority-weighted coverage and explicit gaps.
- **Editable question compliance policy.** Protected-characteristic and other
  high-risk question patterns are reviewed and edited through an authenticated
  policy API; unsafe generated questions are replaced before delivery.
- **Bounded real-time transport.** Configurable VAD silence, per-turn audio caps,
  WebSocket frame/message limits, ai-service auth forwarding, playback-duration-aware TTS,
  barge-in, and `/ready` dependency health checks.
- **Native managed-call workflow.** The Rust runtime includes server-side call creation,
  webhook authentication, idempotent event normalization, and provider event queuing for
  operators who intentionally use a managed call provider. It is never required for the
  local path and does not own interview state. See
  [`docs/CAPABILITY_MATRIX.md`](docs/CAPABILITY_MATRIX.md).
- **Channel-neutral interview domain.** A Rust `interview-domain` crate plus durable
  SQLite channel-session mapping and idempotent provider-event handling. Adapters can
  share one interview engine and report model instead of owning interview state.
- **Assessments, integrity and recruiting workflow.** Python and SQL coding
  exercises scored by tests, consent-gated integrity and device-reuse signals,
  built-in identity checks through an external provider, opt-in fairness
  monitoring with adverse-impact ratios, hiring stages, signed webhooks, and
  native Greenhouse and Lever note connectors. Every score cites the
  candidate's exact words, checked against the transcript. See
  [`docs/RECRUITING.md`](docs/RECRUITING.md) and [`docs/SCORING.md`](docs/SCORING.md).
- **End-to-end integration test** (`ai-service/scripts/e2e_ws_test.py`) that drives the real
  gateway protocol with real synthesized audio — real VAD, barge-in, transcription, agent
  turns, and evidence extraction, nothing mocked.

### Multi-channel status

| Channel capability | Status |
|---|---|
| Existing web voice interview | Implemented and tested |
| Native Rust speech studio / local neural TTS+ASR | Implemented and tested with operator-supplied models |
| Channel-neutral session/message API | Implemented and tested |
| Twilio voice (inbound/outbound, gather/transcribe) | **Implemented, not live-verified** |
| Twilio Media Streams real-time audio | **Implemented, not live-verified** |
| WhatsApp text interviews | **Implemented, not live-verified** |
| WhatsApp voice-note interviews | **Implemented, not live-verified** |
| WhatsApp live voice calls | **Blocked / unverified** |
| Microsoft Teams scheduling, reminders and bot chat | **Implemented, simulated tests only; not live-verified** |
| Microsoft Teams transcript evaluation | **Implemented, simulated tests only; not live-verified** |
| Teams autonomous live participation | **Blocked — see [`docs/RUSTY_TEAMS_AUDIT.md`](docs/RUSTY_TEAMS_AUDIT.md)** |

Provider adapters require approved accounts, tenant permissions, public HTTPS
webhooks, and live validation. See [`docs/ROADMAP.md`](docs/ROADMAP.md) for the
dependency-ordered plan and exact blockers.

## Who it's for / Use cases

- **Teams exploring voice-first AI interviewing** who want a genuinely end-to-end local
  reference implementation rather than a slide deck.
- **Engineers studying real-time voice pipelines** — the gateway/ai-service split shows how
  to keep transport correctness independent of model latency.
- **Anyone who wants an inspectable, no-cloud assessment loop** with a visible evidence
  graph.

## What it is not

- **Not a production product.** This is a working MVP with three built-in templates and a
  real local voice path. See [`docs/internal/ROADMAP_HONEST.md`](docs/internal/ROADMAP_HONEST.md)
  and [`docs/internal/BASELINE_AUDIT.md`](docs/internal/BASELINE_AUDIT.md) for what is
  verified versus still open.
- **Not remotely deployable as-is.** Logical tenant isolation exists, but there is no
  TLS, principal key rotation/revocation service, per-user recruiter login, or
  distributed quota enforcement. Rate limiting and per-session turn tokens are partial
  safeguards. See [`SECURITY.md`](SECURITY.md) and
  [`docs/SECURITY_MODEL.md`](docs/SECURITY_MODEL.md).
- **Not a general-purpose Python library.** `ai-service` is published on PyPI as
  [`pyinterviewbot-ai` 0.1.5](https://pypi.org/project/pyinterviewbot-ai/) (Python 3.11+),
  but installing it alone still expects local model configuration. Run it from this repo
  unless you specifically want that.
- **No live E2E in CI.** CI runs deterministic mock-provider tests; the real integration
  test needs Ollama and a downloaded Piper voice, so it is run locally.

## Project status

**Working MVP / early prototype.** Version 0.1.5, including the 2026-10-28 tenant-isolation and
multi-channel work. The local web voice path, deterministic mock path, native Rust
runtime, recording controls, channel-neutral API, scheduler, reminders, Twilio
voice/Media Streams, WhatsApp text/voice-note intake, and Google/Outlook event
creation are implemented and locally tested. Live Twilio/WhatsApp/Google/Microsoft
validation remains pending. The [Teams adapter](docs/TEAMS.md) is tested against
simulated Microsoft endpoints only, and cannot join meetings. Enterprise IAM/RBAC (per-tenant OIDC, SAML 2.0, SCIM 2.0,
group-to-role mapping, and an admin console) is designed but not implemented;
see the
[tenant IAM/RBAC design](docs/superpowers/specs/2026-10-28-tenant-iam-rbac-design.md).
See [`docs/ROADMAP.md`](docs/ROADMAP.md),
[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md), and [`CHANGELOG.md`](CHANGELOG.md).

## What is tested

**Well**: automated tests run the real code, including failures, against the real database or service it needs. **Partly**: only some paths are tested, or a local stand-in replaces the outside service. **No**: no automated test runs it. Try anything not marked **Well** with your own setup before you rely on it.

| Area | Tested | How | Not tested |
|---|---|---|---|
| Interview flow, scoring, reports, review | **Well** | 226 Python tests with a practice model | How fair or accurate a real model is |
| Sign-in, tenants kept apart, retention, audit | **Well** | Python tests with a real SQLite file | An independent security review |
| Rust voice server | **Partly** | 136 Rust tests | A real phone call |
| Running candidates' code | **Partly** | Python tests on this machine | An independent review of the sandbox |
| Twilio, calendars, Teams, Voxora | **Partly** | Stand-ins | Real accounts |
| Speech recognition and speech | **No** | Only small parts | Real audio with a real model |

Last checked: 2026-12-23.

## Installation

Prerequisites:

- Rust (stable) + Cargo
- Python 3.11+ and [`uv`](https://docs.astral.sh/uv/)
- Node.js + npm
- [Ollama](https://ollama.com) running locally, with `ollama pull qwen2.5:7b-instruct`
- `ffmpeg` on your PATH (used by the integration test script for resampling)

Published release: [`pyinterviewbot-ai` 0.1.5](https://pypi.org/project/pyinterviewbot-ai/) (Python 3.11+). It contains the ASR/LLM/TTS service only; the repo checkout remains the supported path because local model configuration is required.

```bash
# 1. Pull the LLM
ollama pull qwen2.5:7b-instruct

# 2. ai-service: install deps + download the Piper voice
cd ai-service
uv sync
mkdir -p models
uv run python -m piper.download_voices --download-dir models en_US-lessac-medium

# 3. gateway
cd ../gateway
cargo build --release

# 4. candidate-client
cd ../candidate-client
npm install
```

## Quick start

Three processes, each in its own terminal:

```bash
# ai-service (port 8000)
cd ai-service && uv run uvicorn pyinterviewbot_ai.main:app --host 127.0.0.1 --port 8000

# gateway (port 8787)
cd gateway && RUST_LOG=info cargo run --release

# candidate-client (port 5173)
cd candidate-client && npm run dev
```

Then open `http://localhost:5173` — test your microphone, begin the interview, and talk.
Open `http://localhost:5173/recruiter` in another tab to watch the transcript and evidence
graph fill in as you go. The recruiter view prompts for a tenant principal API key on a
`401`/`403` and keeps it in `sessionStorage` for the tab; it never embeds a key in the
build.

### Gateway authentication

The Rust WebSocket gateway now requires a token when `GATEWAY_API_KEY` is set:

```bash
GATEWAY_API_KEY=change-me cargo run -p gateway
# ws://127.0.0.1:8787/ws/interview?token=change-me
# or Authorization: Bearer change-me
```

If unset, the gateway is local-development mode; bind it to loopback and do
not expose it. `/health` stays unauthenticated; `/ready` checks ai-service.

When ai-service requires a key, set the same value for the gateway as
`AI_SERVICE_API_KEY` (or `PYINTERVIEWBOT_API_KEY`) so it can forward it:

```bash
PYINTERVIEWBOT_API_KEY=change-me GATEWAY_API_KEY=gw-secret cargo run -p gateway
```

## Authentication and retention

Every non-health ai-service endpoint requires authentication:

- For interview/session, channel, and compliance traffic, configure
  `PYINTERVIEWBOT_PRINCIPALS` and send a principal key as `X-API-Key: ...` or
  `Authorization: Bearer ...`. The key's `subject` is the tenant. Data is
  visible only to that subject; `admin` roles may cross tenants, and foreign
  IDs return `404`.
- `PYINTERVIEWBOT_API_KEY` remains a legacy utility identity. It is rejected
  with `403` on session, channel, and compliance routes; non-loopback
  deployments must configure principals before serving interviews.
- If both are unset, only loopback clients are accepted; a network-exposed
  service fails closed instead of serving transcripts to anyone who can reach
  the port.
- On upgrade, set `PYINTERVIEWBOT_LEGACY_SESSION_OWNER` before starting the upgraded service
  to assign existing sessions and channel mappings to the right tenant.
  Routed sessions inherit their workflow owner automatically.
- A valid per-session token does not grant cross-tenant access; tenant matching
  is checked first.
- `DELETE /sessions/{id}` deletes the session, transcript, evidence, and review
  rows for a retention request.
- `POST /sessions` returns a per-session `session_token` (stored as a SHA-256
  hash). The gateway forwards it on `/turn`. Set
  `PYINTERVIEWBOT_REQUIRE_SESSION_TOKEN=1` to reject turns that lack it, even
  when the caller has the global API key.
- `PYINTERVIEWBOT_RATE_LIMIT` (requests per `PYINTERVIEWBOT_RATE_WINDOW_SECONDS`,
  default 120/60s) applies per API key or client IP. `0` disables the
  in-process limiter; use a shared proxy limit for multi-worker deployments.

### Workflow authorization

Workflow routes also use the principals/roles map:

```bash
PYINTERVIEWBOT_PRINCIPALS='{"alice-key":{"subject":"alice","roles":["owner","author","deployer"]},"bob-key":{"subject":"bob","roles":["approver"]}}'
PYINTERVIEWBOT_PRODUCTION_BINDING_REVISION=prod-2026-10
```

The gateway forwards one ai-service key, so its key's subject must match the
workflow owner. Run one gateway process per tenant; do not point several tenants
at one gateway process.

Published workflow versions are immutable and content-hashed. Promotion requires
the same hash to pass the fixed mock sandbox, receive an approval from the
assigned approver, and match a capable production binding. Rollback requires the
same production binding fingerprint.

New sessions can optionally request the active production workflow by UUID:

```bash
curl -X POST http://127.0.0.1:8000/sessions \
  -H "X-API-Key: alice-key" -H "Content-Type: application/json" \
  -d '{"workflow_id":"00000000-0000-0000-0000-000000000000"}'
```

The route is resolved before the session is created and the workflow's template
snapshot is pinned on that session. Turns, reports, priorities, and review keep
using the pin after later promotions, rollbacks, or disablement. Omitting
`workflow_id` preserves the legacy `template_id` path; no workflow is selected
automatically. The gateway forwards `PYINTERVIEWBOT_WORKFLOW_ID` when set. See
[`docs/WORKFLOWS.md`](docs/WORKFLOWS.md).

The gateway forwards its ai-service key automatically. `/health` remains
unauthenticated for probes. Session tokens are defense-in-depth; the tenant
boundary is enforced separately on every session, channel, compliance, and
workflow route. See [`docs/SECURITY_MODEL.md`](docs/SECURITY_MODEL.md).

## Provider selection and mock mode

**Defaults.** The LLM provider defaults to `voxora` when Voxora env
(`VOXORA_BASE_URL` + `VOXORA_API_KEY`) is configured — Voxora Studio is the
ecosystem dependency that owns model routing and billing. When Voxora is not
configured, the LLM default falls back to `local` (Ollama) with a recorded
WARNING, so standalone deployments keep working with zero extra env. ASR and
TTS always default to `local` (speech happens inside Voxora voice sessions;
transcripts are consumed, not re-implemented). An explicit
`PYINTERVIEWBOT_LLM_PROVIDER` always wins over the conditional default, and
unknown values fail closed.

```bash
# Fully offline deterministic flow: no Ollama, Piper voice, or Whisper weights
PYINTERVIEWBOT_PROVIDER=mock \
  uv run uvicorn pyinterviewbot_ai.main:app --host 127.0.0.1 --port 8000

# Or select providers individually
PYINTERVIEWBOT_ASR_PROVIDER=local
PYINTERVIEWBOT_TTS_PROVIDER=local
PYINTERVIEWBOT_LLM_PROVIDER=local

# Route interview LLM decisions through Voxora Studio (ADR-3D-LLM)
PYINTERVIEWBOT_LLM_PROVIDER=voxora
VOXORA_BASE_URL=https://voxora.example.com
VOXORA_API_KEY=...                # Voxora service-scoped key (never shared)
# optional: VOXORA_TIMEOUT_SECONDS, VOXORA_MAX_RETRIES,
#           PYINTERVIEWBOT_VOXORA_MODEL_PROFILE
# optional: carrier for phone interviews, e.g. an employer's Amazon Connect
# (must be enabled in Voxora; unset = Voxora's default provider)
PYINTERVIEWBOT_VOXORA_TELEPHONY_PROVIDER=amazon-connect

# Or run fully standalone (no Voxora): templates + simulations offline
PYINTERVIEWBOT_LLM_PROVIDER=mock      # CI / demo
```

### Ecosystem boundary (no duplication)

Telephony (Twilio), the voice-session runtime, and OpenRouter/model routing
live in [Voxora Studio](https://github.com/Mullassery/Voxora-Studio) and are
reached **only** through its documented HTTP contracts (never imports):
`VoxoraClient` covers `/api/v1/ai/decide` (LLM), `/api/v1/voice-sessions`
(create/get/terminate/transcript/instructions, keypad turns via
`submit_voice_turn(..., dtmf=)`, recruiter handoff via `escalate_voice_session`) - see `ai-service/src/pyinterviewbot_ai/voxora_client.py`
and `ai-service/tests/test_voxora_client.py`. The in-repo OpenRouter module
was removed after the Voxora redirect (see `docs/migration.md` for the
extraction record and rollback notes). `GET /providers` (authenticated)
reports configured providers, capabilities, and health in standalone modes. The self-hosted Rust voice runtime lives in `voice-runtime/` and is
built/tested with the workspace. The managed-call workflow is optional and is
never required—see [`docs/CAPABILITY_MATRIX.md`](docs/CAPABILITY_MATRIX.md).

## Native Rust voice endpoints

The gateway exposes the in-repo Rust speech studio and optional managed-call
workflow directly (same gateway auth: Bearer token or `?token=`):

```bash
# Studio lifecycle and speech
curl -H "Authorization: Bearer $GATEWAY_API_KEY" \
  http://127.0.0.1:8787/native/voice/health
curl -H "Authorization: Bearer $GATEWAY_API_KEY" \
  http://127.0.0.1:8787/native/voice/capabilities
curl -H "Authorization: Bearer $GATEWAY_API_KEY" \
  http://127.0.0.1:8787/native/voice/engines
SID=$(curl -s -X POST -H "Authorization: Bearer $GATEWAY_API_KEY" \
  http://127.0.0.1:8787/native/voice/sessions | jq -r .session_id)
curl -H "Authorization: Bearer $GATEWAY_API_KEY" -H 'content-type: application/json' \
  -X POST http://127.0.0.1:8787/native/voice/sessions/$SID/speak \
  -d '{"text":"Tell me about the system."}' --output speech.pcm
curl -H "Authorization: Bearer $GATEWAY_API_KEY" -H 'content-type: application/json' \
  -X POST http://127.0.0.1:8787/native/voice/sessions/$SID/speak/stream \
  -d '{"text":"Tell me about the system."}' --output speech-stream.pcm
curl -H "Authorization: Bearer $GATEWAY_API_KEY" -H 'content-type: application/octet-stream' \
  -X POST 'http://127.0.0.1:8787/native/voice/sessions/'$SID'/transcribe?sample_rate=16000' \
  --data-binary @answer.pcm
# Explicit recording (never automatic; in-memory until cleared/session close)
curl -H "Authorization: Bearer $GATEWAY_API_KEY" -H 'content-type: application/octet-stream' \
  -X POST 'http://127.0.0.1:8787/native/voice/sessions/'$SID'/record?sample_rate=16000' \
  --data-binary @answer.pcm
curl -H "Authorization: Bearer $GATEWAY_API_KEY" \
  http://127.0.0.1:8787/native/voice/sessions/$SID/recording.wav --output recording.wav
curl -X DELETE -H "Authorization: Bearer $GATEWAY_API_KEY" \
  http://127.0.0.1:8787/native/voice/sessions/$SID/recording

curl -X DELETE -H "Authorization: Bearer $GATEWAY_API_KEY" \
  http://127.0.0.1:8787/native/voice/sessions/$SID

# Optional managed-call workflow (server-only credentials)
curl -H "Authorization: Bearer $GATEWAY_API_KEY" \
  http://127.0.0.1:8787/native/managed-call/status
```

The default speech engine is the deterministic mock (`/native/voice/capabilities`
reports `engine: "mock"`). To enable the real local neural engine, build the
gateway with `--features local-neural`, set `VOICE_ENGINE=neural`, and provide
model paths:

```bash
cargo run -p gateway --features local-neural
# NEURAL_TTS_MODEL=/models/en_US-lessac-medium.onnx
# NEURAL_TTS_TOKENS=/models/tokens.txt
# NEURAL_TTS_LEXICON=/models/lexicon-en-us.txt
# NEURAL_ASR_ENCODER=/models/tiny.en-encoder.int8.onnx
# NEURAL_ASR_DECODER=/models/tiny.en-decoder.int8.onnx
# NEURAL_ASR_TOKENS=/models/tiny.en-tokens.txt
# VOICE_ENGINE=neural
```

The neural path uses `sherpa-onnx` (Apache-2.0) with operator-supplied VITS/Piper
TTS and Whisper ASR weights. Models are not bundled; verify their terms before
deployment. Configure the optional managed-call workflow with
`MANAGED_CALL_API_KEY`, `MANAGED_CALL_BASE_URL`, and
`MANAGED_CALL_WEBHOOK_SECRET` (plus
`MANAGED_CALL_WEBHOOK_AUTH_MODE=bearer|hmac`); no provider account is required
for the local path. Webhook bodies are size-limited, authenticated in constant
time, and de-duplicated before normalization. Transport retries use
`MANAGED_CALL_MAX_RETRIES` (default 2) and `MANAGED_CALL_RETRY_BASE_MS`
(default 200) with exponential backoff for retryable failures.

`/native/voice/engines` lists registered speech engines, default selection, and
health.

## Canonical call state

The optional call lifecycle is **off by default**. Enable it with:

```bash
GATEWAY_CALLS_ENABLED=true \
GATEWAY_CALL_DB_PATH=data/calls.db \
GATEWAY_CALL_RETENTION_DAYS=90 \
GATEWAY_CALL_UNMATCHED_RETENTION_HOURS=24 \
cargo run -p gateway
```

The Rust gateway is the only writer of the call database. Python must use the
authenticated `/calls` API and must not open this SQLite file. Provider event
IDs are de-duplicated, out-of-order events are ignored by mapped sequence, and
events received before call linking are replayed after the provider call ID is
known. Twilio status callbacks are tagged with the internal call UUID; Vapi
metadata receives `pyinterviewbot_call_id` and `interview_session_id`.

See [`docs/CALL_STATE.md`](docs/CALL_STATE.md) for routes, retention, backup,
restore, state transitions, and capability ownership.

## Twilio voice configuration

The gateway exposes Twilio Programmable Voice webhooks for gather/transcribe
interviews:

```bash
TWILIO_AUTH_TOKEN=... TWILIO_PUBLIC_BASE_URL=https://your-public-host TWILIO_ACCOUNT_SID=AC... TWILIO_FROM_NUMBER=+15550001111 cargo run -p gateway
```

Routes:

- `POST /channels/twilio/voice/inbound` — signed inbound call webhook.
- `POST /channels/twilio/voice/turn` — signed gather result webhook.
- `POST /channels/twilio/voice/status` — signed call lifecycle callback.
- `POST /twilio/calls` (alias `/channels/twilio/voice/calls`) — authenticated
  outbound call creation (`{"to":"+1555...","external_id":"candidate-1"}`).
- `POST /twilio/messages` — authenticated Twilio Messaging API send for SMS or
  WhatsApp (`{"to":"+1555...","body":"...","channel":"sms|whatsapp"}`), with
  optional `from` and `media_url`.
- `POST /channels/twilio/message-status` — signed SMS/WhatsApp status callback.
- `POST /channels/twilio/voice/start` — tokenized TwiML entry for outbound calls.
- `POST /channels/twilio/voice/stream` — signed TwiML `<Connect><Stream>` entry.
- `GET /channels/twilio/voice/media` — tokenized WebSocket media stream. It
  decodes Twilio μ-law 8kHz audio, runs VAD turn detection at 16kHz, transcribes,
  advances the interview, and returns μ-law TTS audio. Playback sends 20ms
  frames and sends a Twilio `clear` event on detected barge-in.

Signatures use the documented `X-Twilio-Signature` HMAC-SHA1 scheme over the
public URL plus sorted POST parameters. Call SID and speech text form the
idempotent event ID. Live calls require an approved Twilio account and public
HTTPS callback URL; only signed mock-engine webhooks have been verified locally.
Media Streams are implemented and locally smoke-tested. Live call validation and
provider-specific media-limit behavior remain unverified.

WhatsApp support reuses the Twilio signature/media configuration:

- `POST /channels/whatsapp/inbound` — signed text and voice-note webhook.
- `POST /channels/whatsapp/status` — signed delivery/read status callback.

Voice notes are downloaded only from allowed Twilio hosts over HTTPS, capped at
10 MiB, and transcribed via the configured ASR provider. The first inbound
message receives the opening question; subsequent messages advance the shared
interview. Messaging-window/template enforcement and WhatsApp live calling remain
pending.

## Calendar integrations

Google Calendar and Microsoft Graph/Outlook are supported for interview event
creation. Microsoft events can request a Teams online meeting; Google events can
request a Meet conference. Credentials stay server-side.

```bash
# Static access token or refresh-token OAuth
GOOGLE_CALENDAR_ACCESS_TOKEN=...       # or GOOGLE_CALENDAR_REFRESH_TOKEN + client creds
GOOGLE_CALENDAR_ID=primary
MICROSOFT_GRAPH_ACCESS_TOKEN=...       # or MICROSOFT_REFRESH_TOKEN + client creds
MICROSOFT_GRAPH_USER_ID=               # optional; defaults to /me
```

```bash
curl -X POST http://127.0.0.1:8787/calendars/events \
  -H "Authorization: Bearer $GATEWAY_API_KEY" -H "Content-Type: application/json" \
  -d '{"provider":"outlook","subject":"Senior Backend Interview",
       "description":"Interview with PyInterviewBot","start":"2026-10-26T10:00:00Z",
       "end":"2026-10-26T11:00:00Z","timezone":"UTC",
       "attendees":["candidate@example.com"],"create_online_meeting":true}'
```

`GET /calendars/providers` reports configured providers. Scheduled calendar
events use `POST /schedules` with `"action":"calendar_event"` and a payload
matching the event request. Live Google/Microsoft validation requires OAuth
client configuration and tenant consent; no live calendar API call has been run.

## Microsoft Teams

The Teams adapter schedules interviews with a calendar invitation, reminds
candidates, holds text interviews in a bot chat, and grades the transcript of a
meeting that people held, with quotes linked to meeting times. Transcripts need
recorded consent. Setup, API, limits and the live validation steps are in
[`docs/TEAMS.md`](docs/TEAMS.md).

- **For AI voice interviews, use the web interview.** The AI cannot join a Teams
  call.
- **Use Teams for interviews that people hold**, once the adapter has passed
  validation in a real tenant. So far it has only simulated tests.
- **Rusty Teams is not a good base for interviews.** It is an unofficial desktop
  client that depends on a person's browser session, and its calls are unstable.
  The adapter uses official Microsoft APIs instead. See the
  [audit](docs/RUSTY_TEAMS_AUDIT.md#is-rusty-teams-good-for-interviews).

## Scheduled outbound actions

A durable SQLite-backed scheduler sends WhatsApp messages or starts Twilio calls
at a requested time. It is admin-authenticated, idempotent, bounded-retry, and
survives gateway restarts:

```bash
# Schedule a WhatsApp message
curl -X POST http://127.0.0.1:8787/schedules \
  -H "Authorization: Bearer $GATEWAY_API_KEY" -H "Content-Type: application/json" \
  -d '{"action":"whatsapp_message","external_id":"+15551234567",
       "send_at":"2026-10-26T09:00:00Z",
       "payload":{"body":"Your interview starts in 10 minutes."},
       "idempotency_key":"invite-candidate-1"}'

# Schedule a Twilio call
curl -X POST http://127.0.0.1:8787/schedules \
  -H "Authorization: Bearer $GATEWAY_API_KEY" -H "Content-Type: application/json" \
  -d '{"action":"twilio_call","external_id":"candidate-1",
       "send_at":"2026-10-26T10:00:00Z","payload":{"to":"+15551234567"}}'

curl -H "Authorization: Bearer $GATEWAY_API_KEY" http://127.0.0.1:8787/schedules
curl -X DELETE -H "Authorization: Bearer $GATEWAY_API_KEY" \
  http://127.0.0.1:8787/schedules/<id>
```

Configuration: `SCHEDULER_DB_PATH` (default `data/schedules.db`),
`SCHEDULER_INTERVAL_SECONDS` (default 5), `TWILIO_WHATSAPP_FROM` for WhatsApp
sends, and `TWILIO_SMS_FROM`/`TWILIO_FROM_NUMBER` for SMS. Scheduled message
actions use `"action":"twilio_message"` with a Twilio message payload. Failed
actions retry with bounded backoff and become terminal after three attempts.
Stale `dispatching` claims are recovered after five minutes.

## Interview reminders

Reminders are planned into the same durable scheduler used for outbound actions.
They support WhatsApp, SMS, and optional reminder calls at configurable offsets:

```bash
curl -X POST http://127.0.0.1:8787/reminders \
  -H "Authorization: Bearer $GATEWAY_API_KEY" -H "Content-Type: application/json" \
  -d '{"interview_id":"interview-1","external_id":"+15551234567",
       "start_at":"2026-10-27T10:00:00Z",
       "offsets_minutes":[1440,60,10],
       "channels":["whatsapp","sms","voice"],
       "message":"Interview reminder: starts in {minutes} minutes."}'
```

Each channel/offset becomes a `twilio_message` or `twilio_call` schedule with an
idempotency key derived from interview, offset, and channel. Re-posting the same
reminder request returns the existing schedule IDs instead of duplicating sends.
Past offsets are skipped. Delivery uses the scheduler worker and its bounded
retries; live Twilio validation remains required.

## Channel-neutral interview API

Channel adapters share one interview engine and one durable session mapping:

```bash
# Create or resume an interview for an external channel identity
curl -X POST http://127.0.0.1:8000/channels/twilio_voice/sessions \
  -H "X-API-Key: change-me" -H "Content-Type: application/json" \
  -d '{"external_id":"+15551234567","template_id":"backend_engineer"}'

# Channel starts also accept an optional active production workflow_id
curl -X POST http://127.0.0.1:8000/channels/twilio_voice/sessions \
  -H "X-API-Key: change-me" -H "Content-Type: application/json" \
  -d '{"external_id":"+15551234567","workflow_id":"00000000-0000-0000-0000-000000000000"}'

# Submit one idempotent candidate message; duplicate event IDs return the same result
curl -X POST http://127.0.0.1:8000/channels/twilio_voice/messages \
  -H "X-API-Key: change-me" -H "Content-Type: application/json" \
  -d '{"external_id":"+15551234567","event_id":"CA123:turn-1","text":"I owned the design."}'
```

Supported channel identifiers: `web`, `twilio_voice`, `whatsapp_text`,
`whatsapp_voice_note`, `teams`. The shared domain and durable mapping are
implemented. Twilio voice/Media Streams and WhatsApp text/voice-note adapters are
implemented but not live-verified, and so is the Teams adapter; live Teams
participation is blocked. See [`docs/TEAMS.md`](docs/TEAMS.md) and
[`docs/ROADMAP.md`](docs/ROADMAP.md).

## Templates, reports, and human review

```bash
# Start a specific template (default: rag_architect)
curl -X POST http://127.0.0.1:8000/sessions \
  -H "X-API-Key: change-me" -H "Content-Type: application/json" \
  -d '{"template_id":"backend_engineer"}'

# Evidence-linked report and append-only human correction
curl http://127.0.0.1:8000/sessions/<id>/report -H "X-API-Key: change-me"
curl -X POST http://127.0.0.1:8000/sessions/<id>/review \
  -H "X-API-Key: change-me" -H "Content-Type: application/json" \
  -d '{"node":"failure_handling","reviewer":"alice","decision":"confirm","note":"verified"}'
```

Available templates: `GET /templates`, including `behavioral_interview` for
STAR-style behavioral interviews and the role-specific technical templates.
Reports are decision-support only, always require human review, and do not
evaluate accent, attractiveness, emotion, personality, protected traits, or
unrelated communication style.

### Recruiter priorities

```bash
curl -X PUT http://127.0.0.1:8000/sessions/<id>/priorities \
  -H "X-API-Key: change-me" -H "Content-Type: application/json" \
  -d '{"priorities":[
       {"node":"failure_handling","priority":"must_have","weight":5},
       {"node":"consistency","priority":"important","weight":3},
       {"node":"incident_response","priority":"nice_to_have","weight":1}]}'
```

`GET /sessions/<id>/priorities` returns effective priorities. Reports include
`priority_weighted_coverage`, `priority_gaps`, and `red_flags` with severity,
evidence turn, and quote. Red flags are evidence/process signals, not findings
of dishonesty or unsuitability.

### Medical, protected-trait, and compliance guard

`GET /compliance/policy` lets an authorized reviewer inspect every category and
regex. `PUT /compliance/policy/{category}` edits labels, descriptions, enabled
state, and patterns; invalid regexes are rejected. `POST
/compliance/policy/reset` restores defaults. Unsafe LLM-generated questions are
replaced with a safe template question before the candidate hears them. This is
a defensive filter, not legal advice; jurisdiction-specific review is still
required.

Personality/MBTI inference is intentionally not part of candidate evaluation:
it is not validated for hiring decisions and would create legal/ethical risk.

### Report exports

```bash
# markdown | html | csv | json
curl -H "X-API-Key: change-me" -o report.md \
  "http://127.0.0.1:8000/sessions/<id>/report/export?format=markdown"
curl -H "X-API-Key: change-me" -o report.html \
  "http://127.0.0.1:8000/sessions/<id>/report/export?format=html"
```

HTML exports escape all candidate/model text. Exports include rubric evidence,
candidate quotes, model-inference notes, human review decisions, uncertainty, and
limitations. No hire/no-hire recommendation is generated.

## Resume/JD parsing and rubrics

The interview engine is no longer limited to the seeded demo claim. The
deterministic document module extracts skills from resume/JD text and builds a
competency rubric grounded in actual resume sentences:

```python
from pyinterviewbot_ai.documents import build_rubric

rubric = build_rubric(job_description_text, resume_text, max_competencies=4)
for competency in rubric.competencies:
    print(competency.name, competency.evidence_prompts)
```

The ai-service exposes `POST /documents/parse` with `{"text": ..., "kind":
"resume", "job_description": ...}`. PDF parsing is optional via `pypdf`.
No network/LLM call is involved, so claims cannot be hallucinated.

## Python SDKs and the Voxora bridge (opt-in)

The supported integration path for Voxora-backed interviews is the two sibling
Python packages: `voxora-sdk` wraps
Voxora's HTTP contracts and signed webhooks, and
`pyinterviewbot-sdk` wraps this
repo's ai-service API and provides the optional `VoxoraInterviewBridge`
(`pip install -e "pyinterviewbot-sdk[bridge]"` from a checkout; neither package is on PyPI yet). Both install independently;
only the `[bridge]` extra depends on `voxora-sdk`. Design and constraints:
[`docs/superpowers/specs/2026-11-22-voxora-python-sdk-integration-design.md`](docs/superpowers/specs/2026-11-22-voxora-python-sdk-integration-design.md).

Standalone native voice (Rust gateway/runtime, local or mock providers) remains
the default and is unchanged. Bridge mode is opt-in: it needs Voxora's
per-event webhook dispatch and silent bridge agent, a granted contact consent
record, and a matching webhook secret; default Voxora sessions still speak the
mock agent's script. Neither SDK has been verified against live providers.

Known in-repo caveats that **remain until separately fixed**: the existing
`ai-service/src/pyinterviewbot_ai/voxora_client.py` path defaults to the
unseeded model profile `interview_default` (set
`PYINTERVIEWBOT_VOXORA_MODEL_PROFILE=default` to avoid Voxora's 501), and its
health probe calls the `@health-probe` transcript endpoint (404, reported
unhealthy) instead of `GET /api/v1/health`. The SDKs use `default` and the real
health endpoint, but do not change this legacy client. Voxora still has no
recording-download or usage-listing endpoint, and turn diagnostics require its
compiled Rust extension.

## Usage

**Don't have a working browser mic handy? Run the real pipeline anyway.**
`ai-service/scripts/e2e_ws_test.py` drives the actual gateway WebSocket protocol
end-to-end using real synthesized audio (candidate answers are generated with the same
local Piper voice, resampled to 16kHz, and streamed at real-time pace) — real VAD, real
barge-in, real faster-whisper transcription, real Ollama agent turns, real evidence
extraction. Nothing mocked.

```bash
cd ai-service
uv run python scripts/e2e_ws_test.py
```

(Requires ai-service and gateway both already running, per above.)

### Repository layout

```
gateway/            Rust — audio gateway, VAD, session state machine
voice-runtime/      Rust — provider contracts, runtime lifecycle, events, mocks
ai-service/         Python — ASR/LLM/TTS orchestration, evidence engine, SQLite
  providers/        local/mock speech/language contracts
  scripts/          e2e_ws_test.py — full real-pipeline integration test
candidate-client/   Vite/TS — candidate voice UI + /recruiter view
docs/
  ARCHITECTURE.md   Layered design, what's real vs. simplified, bugs found
```

## Documentation

- [docs/ROADMAP.md](docs/ROADMAP.md) — completed/pending phases, channel matrix, and blockers.
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — layered design, what's real vs. simplified,
  and the two timing bugs found and fixed while building the integration test.
- [docs/internal/ROADMAP_HONEST.md](docs/internal/ROADMAP_HONEST.md) — exactly what's tested, built-but-unverified, and
  not built.
- [CHANGELOG.md](CHANGELOG.md) — release history.
- [SECURITY.md](SECURITY.md) — reporting and current security gaps.
- [docs/SECURITY_MODEL.md](docs/SECURITY_MODEL.md) — threat model and required controls.
- [docs/CAPABILITY_MATRIX.md](docs/CAPABILITY_MATRIX.md) — native Rust runtime vs local
  models, licences and supported capabilities.
- [docs/adr/](docs/adr/) — architecture decision records.
- [docs/internal/BASELINE_AUDIT.md](docs/internal/BASELINE_AUDIT.md) — dated baseline audit
  and upstream research.

## Known issues and deferred work

**Open:**
- TLS/WSS, principal key rotation/revocation and per-user recruiter login, shared
  quotas/audit log, consent/retention controls, bias/validation study, live CI E2E
  for real models.
- Live Twilio voice/Media Streams, WhatsApp, Google Calendar, and Microsoft Graph
  verification with approved accounts and public HTTPS/WSS endpoints.
- Teams validation in a sandbox and a live tenant; autonomous live Teams
  participation.
- Live managed-call provider verification (workflow is contract-tested only).

**Rejected / deferred:**
- Production hiring without compliance review.
- Wholesale rewrite of working Python domain logic into Rust.
- Claiming live multi-channel or Teams/WhatsApp capabilities without provider
  validation.

Full shipped/blocked/rejected detail: [`docs/internal/QUEUE_STATUS.md`](docs/internal/QUEUE_STATUS.md).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for how to set up and test changes, and
[SECURITY.md](SECURITY.md) for the current security gaps. CI runs `cargo fmt`/`clippy`/`test`
for the gateway, `ruff` + `pytest` for `ai-service`, and `tsc` + `npm run build` for the
candidate client. A dependency-audit job runs `cargo audit`, `npm audit`, and
`pip-audit`. Python tests use mock providers and require no models or network.

## Part of LLM Tooling & Intelligence

PyInterviewBot is one of ten tools in the [LLM Tooling & Intelligence](https://github.com/Mullassery#llm-tooling--intelligence) family. Each tool runs on its own and owns one job. Shared contracts between them are being added; this section says plainly which connections exist today and which are planned.

| Layer | Repo | Owns |
|---|---|---|
| Core infrastructure | [PyTokenCalc](https://github.com/Mullassery/PyTokenCalc) | Token counts, the price list, usage reconciliation |
|  | [PyInferenceManager](https://github.com/Mullassery/PyInferenceManager) | Routing model calls across hosted and local providers |
|  | [OpenAnchor](https://github.com/Mullassery/OpenAnchor) | Attributing token usage and cost inside your app |
|  | [PyStreamAI](https://github.com/Mullassery/PyStreamAI) | Serving and deploying your own models |
| Context engineering | [PyContextFold](https://github.com/Mullassery/PyContextFold) | Folding content to fit a token budget, with loss labels |
|  | [PyStreamMCP](https://github.com/Mullassery/PyStreamMCP) | Query planning and source discovery for agents |
|  | [PyStreamPDF](https://github.com/Mullassery/PyStreamPDF) | Turning PDFs into token-budgeted chunks |
| RAG intelligence | [PyVectorHound](https://github.com/Mullassery/PyVectorHound) | Why retrieval is weak |
| Agent observability | [PyAgentHound](https://github.com/Mullassery/PyAgentHound) | Why an agent run failed |
| Applied AI | **PyInterviewBot** (this repo) | Voice AI interviews on local models |

### What this repo owns

**Owns**

- The interview product: voice pipeline, interview flow, rubrics, scoring and recruiter review
- Candidate data it collects, and deleting it

**Does not own** (and who does)

- General model routing: [PyInferenceManager](https://github.com/Mullassery/PyInferenceManager)
- Agent trace debugging: [PyAgentHound](https://github.com/Mullassery/PyAgentHound)
- Consent decisions: [PyConsent](https://github.com/Mullassery/PyConsent)
- Coordinating access and erasure across systems: [PyDSR](https://github.com/Mullassery/PyDSR)
- General PII detection and redaction: [PyPrivacyCore](https://github.com/Mullassery/PyPrivacyCore)

Where this repo's code still overlaps another tool's job, the owner's version is the reference and this repo will delegate to it.

### Works with today

- No family member is called or imported today. LLM, ASR and TTS run on local Ollama, faster-whisper and Piper models.

### Planned family integrations

- Optionally route LLM calls through [PyInferenceManager](https://github.com/Mullassery/PyInferenceManager) to get budgets and `llm-usage.v1` records.
- Send interview traces to [PyAgentHound](https://github.com/Mullassery/PyAgentHound) for debugging.

### Privacy, PII and consent

- Removes candidate identity from answers before scoring (`scoring.redact_identity`), deletes a session with its transcript and evidence on request, and records a `ConsentRecorded` event.
- Planned: store consent as a [PyConsent](https://github.com/Mullassery/PyConsent) record; expose session deletion as a [PyDSR](https://github.com/Mullassery/PyDSR) connector keyed by candidate rather than by session; and ship a [PyPrivacyCore](https://github.com/Mullassery/PyPrivacyCore) processing declaration.
- Scoring candidates is automated decision-making in hiring. It needs a DPIA and GDPR Art. 22 safeguards (human review, a way to contest), and employment use is high-risk under the EU AI Act.
- The family's privacy plumbing is planned to use [PyConsent](https://github.com/Mullassery/PyConsent) (consent decisions), [PyPrivacyCore](https://github.com/Mullassery/PyPrivacyCore) (PII detection and redaction, records of processing, retention, DPIA screening) and [PyDSR](https://github.com/Mullassery/PyDSR) (access and erasure requests), shared with the MarTech tools.

[Browse all projects →](https://github.com/Mullassery)

## License

This project is licensed under the [Apache License 2.0](LICENSE).
