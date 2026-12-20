# Voice capability and licence matrix

Inspected 2026-10-25. This is an engineering reference, not legal advice.
Verify model-weight terms separately from application-code licences before
distribution or commercial use.

| Capability | Native Rust runtime (`voice-runtime/`) | Python local models (default) |
|---|---|---|
| Deployment | In-repo workspace crate; transport-independent library | In-repo Rust gateway + Python service; models on host |
| Application licence | Apache-2.0 (this repo) | Apache-2.0 (this repo) |
| Model-weight terms | No weights bundled; neural feature uses operator-supplied VITS/Piper + Whisper | faster-whisper/Whisper, Ollama model, Piper voice: verify each |
| ASR | Speech-engine contract + mock; optional local Whisper via sherpa-onnx | faster-whisper per-utterance batch |
| TTS | Speech-engine contract + mock; optional local VITS/Piper via sherpa-onnx | Piper, streamed PCM16 |
| Audio processing | PCM16/WAV codec, resampling, RMS/trim/normalize/concat/chunk, explicit in-memory recording/export | Python-side model I/O |
| VAD / turn detection | Runtime lifecycle + gateway `earshot` VAD + configurable silence | `earshot` + configurable trailing silence |
| Interview state ownership | PyInterviewBot (runtime never owns questions/evidence) | PyInterviewBot (SQLite + deterministic FSM) |
| Barge-in / cancellation | Yes: interrupt transition + engine cancellation | Yes, cancels TTS and signals client |
| Bounded audio / capacity | Yes: per-session bytes, max sessions, text limit, idle sweep | Yes: gateway per-turn cap + ai-service ASR body cap |
| Event normalization | Yes: sequenced typed events | HTTP/gateway control messages |
| Managed-call workflow | Yes: server-side create/get/end, webhook auth, idempotent events | Not used |
| Canonical call lifecycle | Yes: gateway-owned SQLite, dedup/ordered events, unmatched replay, optimistic versions, retention | Interview-owned channel events only; Python must not write call state |
| Telephony / WebRTC | No (transport-independent core) | No (raw WebSocket PCM16) |
| Offline / no account | Yes | Yes (after models installed) |
| Status in this repo | Implemented; mock and local neural paths tested | Working, tested |
| LLM routing | Default provider: `voxora` (ai-decide) when Voxora env is configured; falls back to `local` (Ollama) with a WARNING otherwise; `mock` for CI/demo. Contract-tested against live Voxora not yet verified; local/mock untouched |
| Cost | Infrastructure only | Infrastructure only |

## Decision

- Default to the local path.
- Self-host the voice runtime in Rust. Neural inference stays behind replaceable
  provider contracts; do not reimplement models without a documented reason.
- The managed-call workflow is optional, server-side only, and never owns
  interview sequencing/evidence. Keep private credentials off clients.
- Keep interview sequencing, evidence, reports, and retention ownership inside
  PyInterviewBot regardless of provider.

## Call adapter capabilities (2026-10-26)

These are **adapter** capabilities, not vendor marketing claims. A provider is
selected only when configured and when it satisfies every requirement; there is
no silent downgrade.

| Provider | Inbound | Outbound | Realtime audio | Messaging | Voice notes | Streaming transcript | Final transcript | Recording | Transfer | Meeting join | Meeting transcript | Tool calls |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Native | no | no | yes | no | no | yes | yes | yes | no | no | no | no |
| Twilio | yes | yes | yes | yes | yes | no | yes | no | no | no | no | no |
| Vapi | yes | yes | yes | no | no | yes | yes | no | no | no | no | yes |
| WhatsApp | no | no | no | yes | yes | no | yes | no | no | no | no | no |
| Teams | no | no | no | no | no | no | yes | no | no | no | yes | no |

Teams delivers transcripts after the meeting; an earlier version of this table
wrongly listed meeting join. Teams chat runs through the Teams adapter, not
through this call registry, so Messaging stays "no" here. WhatsApp live calling remains blocked/unverified.
Twilio/Vapi/WhatsApp/Recording rows are contract-tested, not live-verified.

## Teams adapter (2026-12-19)

Simulated tests only; no sandbox or live tenant has been used. Details and the
validation steps are in [`TEAMS.md`](TEAMS.md).

| Capability | Status |
|---|---|
| Schedule, move, cancel, invite, remind | Simulated |
| Calendar changes from Outlook | Simulated |
| Bot chat interview, with link code and consent | Simulated |
| Transcript, speaker matching, evidence, report | Simulated |
| Participants, from attendance reports after the meeting | Simulated |
| Call start and end events | Code only; payload unverified |
| Live roster | Not implemented |
| Join, lobby, live audio, playback | Blocked by Microsoft's .NET media library |
