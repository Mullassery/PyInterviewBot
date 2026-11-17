# Voxora as default LLM provider with local fallback (short design)

Date: 2026-11-17
Status: DRAFT (pending human approval)
Repo: PyInterviewBot (ai-service)

## Intent and why

The ecosystem migration already routes LLM decisions through Voxora's
`POST /api/v1/ai/decide` (`providers/voxora.py`, consumer-side contract
tests), but the provider registry still defaults to `local` — so a fresh
deployment runs Ollama by default and Voxora is opt-in. PyInterviewBot is
now a committed Voxora consumer (Voxora owns voice sessions, telephony,
model routing, billing; PyInterviewBot owns interview methodology). The
default should say so: Voxora is the default LLM provider — and when
Voxora is not configured, the deployment falls back to `local` (Ollama)
instead of failing, keeping standalone operation intact.

## What changes

- `providers/registry.py::_select`: the **llm** default becomes voxora
  when no env var names a provider (`PYINTERVIEWBOT_LLM_PROVIDER` /
  `PYINTERVIEWBOT_PROVIDER`); ASR/TTS defaults stay `local` (voxora is
  LLM-only — speech lives inside Voxora voice sessions).
- **Configured-fallback rule (human decision 2026-11-17):** the default
  resolves to `voxora` when Voxora env (`VOXORA_BASE_URL` + 
  `VOXORA_API_KEY`) is present; when Voxora is NOT configured, the
  default falls back to `local` — standalone deployments keep working
  with zero env. Explicit env selection is still honored first and never
  overridden.
- The fallback is recorded, never silent: at provider build time a
  WARNING log states that Voxora env is absent and the LLM provider fell
  back to `local` (with the env names to set for Voxora). Unknown env
  values still fail closed exactly as today.
- `local`/`mock` stay fully intact: explicitly selectable, all existing
  tests keep passing, zero behavioral change when selected. The
  conditional default only applies when NOTHING is selected.

## Turn detection (honest boundary)

Turn detection runs inside Voxora voice sessions and cannot attach to
the transcript-driven interview loop (cross-repo HTTP-only rule; the
text turn loop has no audio stream). With the flip, a deployment against
a configured Voxora server uses Voxora for every LLM decision by
default; when the voice-session wiring lands (the deferred
gateway-redirect slice), turn detection comes with the session — on by
default, nothing to opt into. This change does not fake that wiring.

## Non-goals

- No voice-session creation in the interview flow this slice.
- No change to `voxora_client.py` contract surface.
- No change to explicit-selection behavior or mock/local implementations.

## Verification

- Registry unit tests: default resolves voxora when Voxora env is set;
  falls back to local (with the logged warning) when it is not;
  explicit `local`/`mock`/`voxora` still win; asr/tts defaults unchanged;
  unknown values still fail closed.
- Existing workflow/env fingerprint tests updated for the conditional
  default; full ai-service suite green (`uv run python -m pytest -q`).
- `docs/migration.md` operating-modes note updated.
