# Voxora Python SDK + PyInterviewBot Python SDK integration — design

Date: 2026-11-22
Status: proposed

## Intent

Voxora Studio and PyInterviewBot already split ownership cleanly (Voxora owns
telephony, voice sessions, model routing and billing; PyInterviewBot owns
templates, turns, evidence, rubrics and reports), but the only working consumer
path today is a thin, in-repo HTTP client for `/api/v1/ai/decide`. The user wants
both products wrapped as pip/uv-installable Python packages, with the full
Voxora-backed interview integration implemented in Python on top of those
packages. The existing Rust gateway and native voice stack stay live as the
standalone fallback and are not modified.

## Goals

- `voxora-sdk`: a pip/uv-installable, typed Python wrapper over Voxora's
  documented HTTP contracts, including webhook signature verification.
- `pyinterviewbot-sdk`: a pip/uv-installable, typed Python wrapper over
  PyInterviewBot's ai-service HTTP API.
- `VoxoraInterviewBridge` in the PyInterviewBot SDK: creates a Voxora voice
  session for a PyInterviewBot interview, drives PyInterviewBot turns from
  Voxora events, and speaks PyInterviewBot questions through Voxora
  instructions.
- Fail-closed config, signed webhook verification, event dedupe and
  out-of-order tolerance.
- Standalone/mock deployments of both products remain untouched.
- Each SDK installs and works on its own: `voxora-sdk` never imports
  `pyinterviewbot-sdk` and vice versa; only the optional bridge extra pulls
  both together.
- Voxora sessions without `bridge_mode` behave exactly as before; PyInterviewBot
  deployments without Voxora env keep their local/mock path.
- READMEs document install, usage, boundaries and known gaps.

## Non-goals

- No changes to PyInterviewBot's existing source trees (Rust gateway or
  ai-service). The SDKs are new sibling projects. Two narrowly scoped Voxora
  producer changes are explicitly in scope (see below).
- No removal or disablement of native/Twilio/Vapi voice paths.
- No live Twilio/OpenRouter/CRM verification; only fake-transport and contract
  tests, plus local end-to-end runs where possible.
- No new producer endpoints in Voxora (recording download and usage listing do
  not exist today) and no PyPI publishing in this work.
- No async SDK surface in v0.1. Both SDKs are synchronous; async callers use
  `asyncio.to_thread`, matching the existing PyInterviewBot provider pattern.

## Constraints

- Voxora signs outbound events as `x-voxora-signature: v1=<hex>`, HMAC-SHA256
  over the exact raw JSON body bytes (`voice_sessions.py:145-181`). Verification
  must happen before parsing or trusting any envelope field.
- Voxora seeds only the `default` model profile (`db.py:46,76`); the existing
  PyInterviewBot default `interview_default` is not seeded and returns 501. The
  SDK defaults to `default` and allows an env override.
- Voxora's live turn loop is server-authoritative for speech: spoken content
  comes from the agent or the instruction store, never from the caller
  (`api.py:1106-1113`). PyInterviewBot questions therefore must be delivered as
  mid-call instructions, not injected via `/turns`.
- Mid-call instructions are capability-honest and may return 409
  (`api.py:1076-1086`); the bridge must treat that as a recorded, visible
  failure, not silently drop the question.
- Voice session intake requires contact consent in Voxora and is fail-closed
  (`api.py:805-824`).
- `requires-python >=3.11` for both SDKs, matching PyInterviewBot.

## Approaches considered

1. **Two installable Python SDKs plus a Python bridge, with two small Voxora
   producer changes (chosen).** Both products get reusable pip/uv packages; the
   integration lives in Python. Voxora gains per-event webhook dispatch and a
   silent bridge agent so PyInterviewBot can own caller-turn delivery and all
   spoken content. Tradeoff: a second HTTP hop into PyInterviewBot, local state
   in the bridge, and a small Voxora source change with its own tests.
2. **Extend the in-repo `voxora_client.py` and add a Rust `CallProvider::Voxora`.**
   Fewer moving parts at runtime, but it contradicts the requested pip/uv
   packaging and keeps the integration tied to the gateway. Rejected.
3. **Standalone adapter service between the two products.** Isolated and
   language-neutral, but adds a third deployment and duplicate contracts.
   Rejected as unnecessary for a Python-to-Python integration.

## Voxora producer changes

Both changes are opt-in and preserve independent operation: per-event dispatch
is already a no-op for sessions without a `webhook_url`, and `bridge_mode`
defaults to `false`.

1. **Dispatch every session event, not just terminal ones.** Today
   `POST /voice-sessions/{id}/turns` calls `dispatch_pending_webhooks` only when
   a turn ends or the session terminates (`api.py:1170-1173`), so intermediate
   `turn_completed` events are persisted but never delivered. Add a shared
   `record_and_dispatch_event` helper in `voice_sessions.py` and use it at the
   live-loop event sites (`voice_turn_loop.py:270-284,313-315`) and the
   instruction site (`api.py:1087-1092`). Keep the existing delivery guarantees:
   best-effort, bounded retries, delivery audit rows, and never failing the
   producing path because a webhook failed. Existing terminal dispatch calls
   remain, so a missed intermediate event is still delivered on settle.
2. **Silent bridge agent.** Add `bridge_mode: bool = False` to
   `VoiceSessionAgent` (`models.py:84-88`), persist it with the session, and let
   `build_agent` (`voice_turn_loop.py:138-159`) return a `SilentBridgeAgent` when
   set. It produces empty reply text and never ends the call on its own; the
   PyInterviewBot bridge ends calls explicitly via `/terminate`. At create and
   on each `/turns` call, use the session's bridge mode. Spoken segments then
   come only from PyInterviewBot instructions. OpenRouter mode remains
   untouched: bridge mode is only honored with the mock/no-LLM provider and is
   rejected with a clear error otherwise, so it cannot silently discard a paid
   model reply.

## Independent and combined operation

| Scenario | Expected behavior |
|---|---|
| `pip install voxora-sdk` alone | All Voxora resource clients, health and webhook verification work; no PyInterviewBot import |
| `pip install pyinterviewbot-sdk` alone | All PyInterviewBot session/turn/report clients work with no Voxora env or package |
| Voxora orchestrator used directly | Default sessions still speak the mock agent's scripted lines; webhook dispatch unchanged when no `webhook_url` |
| PyInterviewBot used directly | Native Rust/Twilio/Vapi paths and local/mock providers unchanged; no new required env |
| `pip install pyinterviewbot-sdk[bridge]` | Bridge available; requires both services and matching webhook secret; opt-in only |

The bridge module imports `voxora_sdk` lazily inside its own entry points, so a
plain `pyinterviewbot-sdk` install has no hard dependency on the Voxora SDK.
Tests cover each standalone scenario plus the combined path.

## Voxora feature disposition

| Voxora capability | Disposition |
|---|---|
| Health/ready/overview/system info, audit | SDK resource clients; used by bridge for readiness |
| `POST /api/v1/ai/decide`, model profiles, recorded usage | SDK client; bridge leaves PyInterviewBot's existing LLM provider as the decision path |
| Voice sessions: create/get/terminate/transcript/instructions/turns | SDK client; core of the bridge |
| Event envelopes + HMAC webhooks | SDK verifier; core of the bridge |
| Contacts, suppression, consent-gated intake | SDK client; bridge sends contact data, Voxora enforces consent |
| Calls, telephony provider status, voice provider status | SDK client; bridge reads session/call state |
| Speech analytics from `transcript.ready` | SDK types; bridge stores metadata, never re-ingests as turns |
| Campaigns, audience import, CRM connections/sync | SDK client (full API coverage); not used by the interview bridge |
| Agents, audio assets/batches/variants, voice boost settings | SDK client; documented as mock-first / not injected into live calls |
| Turn-detection diagnostics | SDK client; documented as needing the compiled Rust extension and returning 503 otherwise |
| Recording download, usage listing | Not available in Voxora; documented as gaps, not fabricated in the SDK |

## Package layout

Two new sibling projects under `~/Desktop/Projects`:

```
voxora-sdk/
  pyproject.toml            # name voxora-sdk, import voxora_sdk, uv_build, httpx
  README.md
  src/voxora_sdk/
    __init__.py  client.py  errors.py  models.py  webhooks.py
    resources/   # agents, calls, audio, campaigns, crm, health, voice_sessions, ...
  tests/
pyinterviewbot-sdk/
  pyproject.toml            # name pyinterviewbot-sdk, import pyinterviewbot_sdk
                            # [bridge] extra depends on voxora-sdk only
  README.md
  src/pyinterviewbot_sdk/
    __init__.py  client.py  errors.py  models.py  bridge.py  state.py
  tests/
```

Distribution names use the `-sdk` suffix to avoid colliding with the existing
`PyInterviewBot` and `voxora-studio` distributions. Both use `src/` layout,
`uv_build`, `pip install -e .` and `uv add ./<dir>` support.

## Public API sketch

```python
from voxora_sdk import VoxoraClient, verify_webhook

voxora = VoxoraClient(base_url=..., api_key=..., model_profile="default")
voxora.health.status()
voxora.decide(system_prompt, user_prompt)
session = voxora.voice_sessions.create(...)
voxora.voice_sessions.instructions.create(session["id"], instruction_id, text)
voxora.voice_sessions.turns.submit(session["id"], deltas=[...])
envelope = verify_webhook(headers, raw_body, webhook_secret)
```

```python
from pyinterviewbot_sdk import InterviewBotClient
from pyinterviewbot_sdk.bridge import VoxoraInterviewBridge

bot = InterviewBotClient(base_url=..., api_key=...)
mapping = bot.sessions.create(template_id="...", workflow_id=None)
turn = bot.sessions.turn(mapping.session_id, transcript="...")

bridge = VoxoraInterviewBridge(voxora=voxora, bot=bot, state=..., webhook_secret=...)
link = bridge.start_interview(template_id, contact, agent_id, webhook_url)
bridge.handle_webhook(headers, raw_body)
```

## Bridge behavior

1. `start_interview` calls the PyInterviewBot SDK to create an interview session,
   then calls `voxora.voice_sessions.create` with
   `external_application="pyinterviewbot"`, an opaque bridge-generated
   `external_session_id`, the contact and agent, a `webhook_url`, and
   `session_metadata` carrying PyInterviewBot session/template/workflow/owner
   references (opaque to Voxora), and `agent.bridge_mode=true` so Voxora speaks
   only PyInterviewBot instructions. The mapping is persisted before the Voxora
   call so a crash cannot orphan the interview. The PyInterviewBot opening
   question is delivered as the first instruction once the session is
   `in_flight`.
2. `handle_webhook` receives the per-event webhooks enabled by the Voxora change.
   It verifies the HMAC over raw bytes with a constant-time compare, checks the
   envelope version and `external_application`, and dedupes on `event_id` in
   local state. Invalid or replayed events are acknowledged without side
   effects. No transcript polling is needed.
3. `voice_session.turn_completed` with non-empty `user_text` calls
   PyInterviewBot's turn endpoint. The resulting `ai_text` is sent as a Voxora
   instruction with `instruction_id` derived from the event id. `is_complete`
   terminates the Voxora session. Empty `user_text` (the opening turn) is never
   fed back into PyInterviewBot.
4. `transcript.ready` stores transcript availability and any speech analytics
   on the local mapping; transcript text is not re-ingested, preventing double
   scoring. Terminal events mark the mapping terminal only.
5. Late/out-of-order events are tolerated via event-id dedupe and a stored
   turn cursor. A 409 from instructions is persisted as a visible failure; the
   bridge never claims the question was spoken.

Local state is a stdlib `sqlite3` file with three tables: session mappings,
processed event ids, and session status/cursors. No new external service.

## Configuration

| Variable | Used by | Default |
|---|---|---|
| `VOXORA_BASE_URL`, `VOXORA_API_KEY` | Voxora SDK | required, fail closed |
| `VOXORA_TIMEOUT_SECONDS`, `VOXORA_MAX_RETRIES` | Voxora SDK | 30, 2 |
| `VOXORA_MODEL_PROFILE` | Voxora SDK | `default` (seeded by Voxora) |
| `PYINTERVIEWBOT_BASE_URL`, `PYINTERVIEWBOT_API_KEY` | PyInterviewBot SDK | required, fail closed |
| `PYINTERVIEWBOT_PRINCIPAL_KEY` | PyInterviewBot SDK | principal key sent as `X-API-Key`; legacy keys are rejected by tenant routes |
| `VOXORA_WEBHOOK_SECRET` | bridge | required, must match Voxora's `VOXORA_OUTBOUND_WEBHOOK_SECRET` |
| `VOXORA_WEBHOOK_URL`, `VOXORA_BRIDGE_AGENT_ID`, `VOXORA_BRIDGE_STATE_PATH` | bridge | required / local sqlite path |

The PyInterviewBot SDK stores the `session_token` returned by session creation
and forwards it as `X-Session-Token` on turn calls. Consent is a prerequisite:
Voxora refuses session intake without a granted consent record, so the bridge
documents that requirement and the Voxora SDK exposes contact/suppression
clients to establish it before `start_interview`.

A minimal stdlib `http.server` receiver (`pyinterviewbot_sdk.webhook_server`)
delegates to `handle_webhook`, so the SDK is runnable without adding a web
framework dependency; host apps can call `handle_webhook` directly instead.

## Verification

- Fake-transport contract tests in both SDKs pin the same request/response
  shapes as Voxora's and PyInterviewBot's existing contract tests; no live
  credentials are assumed.
- Webhook tests use Voxora's `signed_envelope_body` algorithm as the reference
  vector: valid signature, tampered body, missing header, wrong version, replay.
- Bridge tests cover happy path, opening-turn skip, duplicate and out-of-order
  events, 409 instruction unsupported, completion/termination, and Voxora or
  PyInterviewBot outage with retry.
- Installability smoke: `pip install -e .`, `uv sync`, `uv build` per package.
- Lint/type checks per package via `ruff check` and `mypy` where available.
- Local end-to-end run against Voxora with `voice-runtime` telephony and mock LLM
  if the environment permits; otherwise documented as not exercised.

## Documentation

Each package gets a README with install, env, quickstart, contract coverage and
honest limitations. The existing `PyInterviewBot/README.md` and
`Voxora-Studio/README.md` get short pointers to the new SDKs and the bridge,
plus the integration caveats found during the audit (profile default, health
probe, webhook verification, missing recording endpoint).

## Review resolutions and open decisions

A builder review raised six gaps. Four are settled as implementation calls:
the SDK includes a minimal stdlib webhook receiver; the PyInterviewBot SDK
sends a principal key and forwards session tokens; consent is a documented
prerequisite with SDK support for establishing it; and distribution names are
fixed above.

Two questions change the shape of the build and need an answer before planning:

1. Voxora persists intermediate `turn_completed` events but only dispatches
   webhooks when a turn ends or the session terminates (`api.py:1170-1173`).
   With both source trees off-limits, the bridge cannot receive caller turns by
   webhook. Options: allow a small Voxora producer change to dispatch each
   event, or keep Voxora untouched and have the bridge poll the transcript
   endpoint for new caller entries. The choice determines the entire event
   source and whether the "no source tree changes" non-goal stands.
2. Voxora's mock agent speaks its own scripted line on every turn and ignores
   the agent system prompt (`voice_turn_loop.py:138-159`), so PyInterviewBot
   instructions are spoken alongside Voxora lines rather than replacing them.
   Options: allow a small Voxora producer change adding a bridge/silent agent
   mode, or accept Voxora's scripted speech and treat PyInterviewBot questions
   as supplemental instructions. This decides whether PyInterviewBot truly
   owns the spoken interview content.

## Left to the implementer

- Exact version numbers at first release.
- Whether to add an async client surface after v0.1.
- Any future PyPI publishing and CI release automation.
- Credentialed live provider verification, which remains a separate milestone.
