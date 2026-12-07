# Competitive intelligence in roadmap and upgrade work

**Policy date:** 2026-10-19

Competitive findings are an input to product decisions, not a one-off report.
Every pending roadmap item, new feature, and routine dependency upgrade should
check the repository's [`AUDIT_FINDINGS.md`](AUDIT_FINDINGS.md) before work
starts, and record the decision in the PR or changelog.

## Required check before building

1. **Read `AUDIT_FINDINGS.md`.** Find the relevant competitor row and the
   ranked next actions. If the finding is stale, update it with a dated source.
2. **Name the competitor and the user problem.** A feature is not justified by
   "competitor has it". State the workflow it unlocks, who needs it, and how
   often. Mark unverified demand as a hypothesis.
3. **Prefer reuse over new code.** Check whether an existing Mullassery repo
   already provides the capability (see `BUNDLES.md` in the profile repo and
   the bundle role file in this repo, when present). Typical reuse:
   - crawling/fetching/robots/SSRF → **MudFish**
   - architecture maps / PR diffs → **CodeAtlas**
   - data-quality contracts / validation → **StatGuardian**
   - token counting / cost tables → **PyTokenCalc**
   - dependency graph / advisories / SBOM → **PyDeepMesh**
   - segmentation / CLV / churn → **ClusterAudienceKit**
   - activation / lineage / PII → **PyReverseETL**
   - fleet state sync → **SyncFleet** (only after conflict resolution)
4. **Choose one disposition:** build, integrate, defer, or reject. Write it
   down. A rejection with a reason is a successful outcome.
5. **For routine upgrades**, check whether the upgrade closes a known
   competitor gap or breaks a differentiated capability. Run the tests that
   cover the affected path; do not merge a green build that silently changes a
   user-visible contract.

## PR / changelog checklist

- [ ] Competitor and source URL/date recorded (or "no direct competitor").
- [ ] User impact and frequency stated; unverified demand labelled.
- [ ] Reuse check done against sibling repos/bundles.
- [ ] Failure mode and rollback considered (especially auth, PII, cost).
- [ ] Docs/roadmap status updated honestly.
- [ ] Tests or a manual verification command included.

## Review cadence

- Refresh the competitor row when a release changes the capability.
- Re-check the full `AUDIT_FINDINGS.md` at least quarterly and before a major
  release.
- If a finding is wrong or stale, correct it in the same PR that relies on it.

## Non-goals

- Copying features for parity.
- Adding a dependency just because a competitor uses it.
- Treating star counts or download counts as proof of user need.

## OSS gap analysis — 2026-10-24

**What matters most here:** provider abstraction and real transports. Hard-coded ASR/LLM/TTS and raw WebSocket PCM16 block service swaps and telephony; formalise the interfaces and adopt WebRTC/telephony from an established open-source voice framework.

Scope: PyInterviewBot 0.1.1 (Apache-2.0). Voice-first interview MVP: Rust WebSocket gateway (VAD, barge-in, deterministic session FSM), Python FastAPI ai-service (faster-whisper, Ollama `qwen2.5:7b-instruct`, Piper, SQLite), TypeScript candidate/recruiter client. Compared against three open-source real-time voice-agent frameworks that a builder could use instead of this stack (named in the private research notes, not in this repository). Evidence: `README.md`, `AUDIT_FINDINGS.md`, `ROADMAP_HONEST.md`, `docs/ARCHITECTURE.md`, `CHANGELOG.md`, `ai-service/pyproject.toml`, `gateway/src`, and verified upstream pages. Where README and older roadmap disagree (auth), the CHANGELOG and source win.

### Comparable OSS projects
| Project | GitHub | License | Last activity | Why it is the comparison |
| --- | --- | --- | --- | --- |
| Framework A | (private notes) | permissive OSS | active (2026-10) | Python voice/multimodal agent framework with streaming STT/LLM/TTS, VAD, interruptions, WebRTC/WebSocket transports and 150+ integrations |
| Framework B | (private notes) | permissive OSS | active (2026-10) | Production WebRTC agent framework with semantic turn detection, telephony, and mix-and-match STT/LLM/TTS |
| Framework C | (private notes) | permissive OSS | last release 2024 | Older open-source voice-agent library for streaming conversations and phone calls; useful as the "what happens when the framework stalls" comparison |

### Capability comparison
| Capability | Ours | Framework A | Framework B | Framework C | Gap |
| --- | --- | --- | --- | --- | --- |
| Real-time streaming voice loop | Yes | Yes | Yes | Yes | Ours is a working end-to-end pipeline, not a stub |
| Barge-in / interruption handling | Yes | Yes | Yes | Yes | Ours cancels Piper synthesis and signals the client; competitors generalise it across providers |
| VAD and end-of-turn detection | Yes | Yes | Yes | Partial | Ours uses earshot plus a fixed 700ms trailing-silence rule; Framework B ships semantic turn detection |
| Provider abstraction (STT/LLM/TTS) | No | Yes | Yes | Yes | Ours hardcodes one implementation each; swapping means editing `asr.py`/`llm.py`/`tts.py` |
| WebRTC transport | No | Yes | Yes | Partial | Ours is raw WebSocket + PCM16; no NAT traversal, jitter buffer or mobile SDKs |
| Telephony (SIP/PSTN) | No | Yes | Yes | Yes | Absent in Ours; matters for phone screening |
| Local/offline model operation | Yes | Yes | Yes | Partial | Ours runs Whisper/Ollama/Piper with no API keys; competitor support varies by plugin |
| Deterministic interview state machine | Yes | Partial | Partial | No | Ours has a pure, 19-test FSM; Framework A and B workflow features are generic conversation graphs |
| Evidence extraction and competency graph | Yes | No | No | No | Ours is the product layer; competitors are frameworks with no assessment model |
| Resume/JD-grounded rubric | Partial | No | No | No | `documents.py` builds a deterministic rubric from text; one seeded scenario remains hardcoded |
| Candidate transcript non-disclosure by protocol | Yes | No | No | No | Ours has no message type that can carry candidate transcript/score to the client |
| Auth, TLS and retention controls | Partial | Partial | Partial | Partial | Ours has API keys and loopback fail-closed but no TLS; retention is delete-only |

### Gaps that matter (ranked)
1. **No provider abstraction (absent).** `docs/ARCHITECTURE.md` says one concrete implementation each for ASR/LLM/TTS and the spec's `SpeechRecognizer`/`LanguageModel`/`SpeechSynthesizer` interfaces are not formalised. Frameworks A and B let users swap 150+ / many services without touching the pipeline. Hurts anyone who needs cloud latency, non-English models, or a different local model. Effort: M.
2. **No WebRTC or telephony (absent).** Ours is raw WebSocket PCM16; there is no jitter buffer, mobile SDK, SIP/PSTN path or TURN story. Frameworks A and B treat WebRTC and telephony as first-class transports. Hurts phone-screen and mobile use cases, which are the volume market for interviewing. Effort: L if built; S-M if delegated to Frameworks A/B.
3. **No measured latency or quality evidence (absent).** `ROADMAP_HONEST.md` lists no scale/latency benchmarks, and the pipeline is sequential per turn with a fixed 700ms silence cut. Competitors market semantic turn detection and low latency. Hurts credibility with production buyers and makes regressions invisible. Effort: M to instrument, S to tune.
4. **Assessment controls are missing (absent).** No consent flow, no audio recording/playback, no bias/EEOC evaluation, no audit trail, no formatted report or export; `ROADMAP_HONEST.md` lists these as not built. This is a hiring-compliance category, so an MVP without them is not deployable regardless of voice quality. Hurts any real employer pilot. Effort: L.
5. **Generalisation beyond the demo is weak (weaker).** One hardcoded competency and scenario, no interview planner, no multi-language, no claim-verification status distinct from evidence confidence. The new deterministic document parser improves JD/resume grounding but does not yet feed a general rubric/planner loop. Hurts repeat use across roles. Effort: M.
6. **Operational surface is thin (weaker).** API keys exist, but no TLS, Dockerfile, rate limiting or CI E2E; ai-service tests cover auth and documents only, and the real pipeline test is local-only. Frameworks A/B have broader test and deployment stories. Hurts self-hosting and contribution velocity. Effort: S-M.

### Where we are differentiated
- **Assessment, not just conversation:** evidence extraction, competency graph, adaptive probing and a recruiter view are built in; the compared frameworks stop at the conversational pipeline.
- **Deterministic correctness:** the session FSM is a pure function with 19 unit tests, and transport correctness does not depend on LLM latency; barge-in and playback-duration handling were validated with real audio.
- **Candidate integrity by construction:** the WebSocket protocol has no transcript/score message type, so the candidate UI cannot leak evaluation data even if it tries.
- **Local-only, no-cloud loop:** faster-whisper + Ollama + Piper with no API keys, which matters for candidate PII and for demos without vendor accounts.
- **Grounded documents:** deterministic resume/JD skill extraction and rubric generation without an LLM call, so claims cannot be hallucinated.

### Disposition
- **Build:** interview planner and multi-competency rubric from parsed JD/resume; explicit claim-verification status; consent/retention configuration; recruiter report with export; latency instrumentation.
- **Integrate/reuse:** adopt an established open-source voice framework for transports, turn detection and provider adapters instead of extending the custom media stack; reuse their client SDKs for mobile/WebRTC. Keep the Rust FSM only if it remains the authoritative interview state layer.
- **Defer/reject:** custom telephony/SIP, custom WebRTC stack, multi-language voice personas, and whiteboard/code-artifact modality until a compliant design partner exists; production hiring recommendations without bias/legal review (reject).

### Sources
- Upstream repositories and documentation for frameworks A-C (accessed 2026-10-24); kept in the private research notes.
- Repo files inspected: `README.md`, `AUDIT_FINDINGS.md`, `ROADMAP_HONEST.md`, `COMPETITIVE_INTELLIGENCE.md`, `docs/ARCHITECTURE.md`, `CHANGELOG.md`, `ai-service/pyproject.toml`, `ai-service/src/pyinterviewbot_ai/{main,agent,documents,db}.py`, `gateway/src`

---

## Vendor A — proprietary end-to-end AI recruiting platform (research date: 2026-10-25)

**Scope:** public product/trust pages only. These are vendor marketing claims,
not independently verified through a trial, API contract, security report, or
customer reference. No vendor source code was copied or used. The vendor's
name and URLs are kept in the private research notes, not in this repository.

### Sources inspected

- The vendor's public product, trust-center and comparison pages (2026-10-25).

### Product map (as described)

| Vendor A module | Claimed capability |
|---|---|
| Hiring loop | One hiring loop: shortlist, outreach, AI interview, virtual interview, offer/checks, onboarding; one candidate record; enterprise HRIS/ATS integration |
| Outreach | Outbound calls, WhatsApp, SMS, email, scheduling, reschedules, time zones, no-show handling, calendar booking, caller-ID-verified calls |
| AI interviewer | Structured conversational first-round technical interviews, adaptive follow-ups, 140+ languages, full-session proctoring, scorecard against hiring criteria and role benchmarks |
| Proctoring | Identity verification, face/voice matching, 3D liveness/deepfake checks, environmental scene analysis, proxy/off-camera-help detection |
| Search and match | JD-to-profile semantic matching, ATS profile reading, fit bands, ranked shortlist, Match Ranking Index with skill-level reasoning |
| Onboarding tutor | Post-hire onboarding mentor, skill-gap analysis, adaptive training paths |
| Candidate marketplace | Candidate-facing certification interview/marketplace |

### Trust / fairness claims

- SOC 2 Type II, ISO 27001, GDPR, CCPA/CPRA; India DPDP claimed in progress.
- Encryption in transit/at rest, role-based access, per-feature data
  minimisation, stated data residency (including India).
- Zero-retention terms with model providers and published deletion timelines.
- Written rubric with transcript quotes under each score.
- No emotion, personality, or mood inference from face or voice.
- Human review before any decision that goes against a candidate.

These claims are useful as product requirements even though they are unverified.

### Capability comparison against PyInterviewBot

| Capability | PyInterviewBot current state | Vendor A claim | Gap / action |
|---|---|---|---|
| Structured adaptive interviews | Implemented and tested (local/mock) | Yes | No core gap; keep evidence-linked reports |
| Behavioral interviews | Implemented (STAR template) | Implied by structured interviews | Add more behavioral role packs and calibration |
| Multi-channel outreach | Partial: Twilio SMS/WhatsApp/voice, scheduler, reminders, calendar events; no email | Calls, WhatsApp, SMS, email | Add email adapter and delivery-status automation |
| Scheduling | Partial: Google/Outlook event creation, offsets/reminders; no availability negotiation or reschedule/no-show loop | Candidate slot selection, reschedules, time zones, no-shows | Build availability engine + reschedule/no-show state machine |
| Calendar integrations | Implemented, not live-verified (Google/Outlook) | Calendar booking | Live OAuth validation and tenant setup |
| Identity verification / proctoring | Implemented without in-house biometrics (2026-12-07): ID checks run by an external provider; consent-gated browser and device-reuse signals for human review | Face/voice ID, liveness, deepfake, environment, tab/gaze/AI-tool checks | High legal/privacy risk. Do not build without explicit consent, DPIA, and jurisdiction review |
| Sourcing / match ranking | Not implemented | Semantic matching, fit bands, ranked shortlist | Evaluate a separate sourcing module; keep assessment/reporting decoupled |
| ATS/HRIS integration | Implemented (2026-12-07): signed webhooks, ATS links, native note connectors for two ATS products | Enterprise HRIS/ATS suites, one candidate record | Add webhook/API adapter boundary; avoid storing more HR data than required |
| Languages | English-first | 140+ languages claimed | Add multilingual ASR/TTS and per-language rubrics; verify model support |
| Explainable scoring | Implemented: rubric evidence, transcript quotes, uncertainty, priorities, red flags, human review, exports | Rubric scorecard + role benchmarks + reasoning | Add role benchmarks/calibration and scorecard versioning |
| Human review | Implemented (append-only reviews; decision-support only) | Human review before adverse decisions | Add enforced adverse-action workflow and audit coverage in ai-service |
| Resume after outage | Backend/UI work was not complete at this snapshot | Not stated | Finish and test resume-window flow |
| Candidate onboarding/upskilling | Not implemented | Onboarding tutor | Out of near-term scope; possibly integrate a separate product |
| Candidate marketplace | Not implemented | Candidate marketplace | Out of scope |
| Compliance certifications | Not held | SOC 2/ISO/GDPR/CCPA claims; DPDP in progress | Complete security controls, DPA/retention policy, and external audit before enterprise sales |
| Audit trail | Partial: gateway actions plus ai-service review/delete/export events | Claimed deletion/verification and security controls | Add read auditing and audit retention/operator access |
| Tenant isolation | Not implemented | Enterprise positioning | Add tenant-scoped credentials and row-level isolation |
| Cost per interview | Not measured | Not published | Add measured latency/cost instrumentation |

### Features worth improving in PyInterviewBot

1. **Scheduling as a workflow, not just an event.** Add candidate availability
   slots, reschedule/cancel handling, no-show follow-up, time-zone display, and
   idempotent reminder regeneration. Reuse the existing scheduler and calendar
   layer.
2. **Email channel.** Add a provider-neutral email adapter with templated
   reminders and delivery-status tracking.
3. **Role benchmarks and scorecard versioning.** Keep evidence-linked reports,
   but add configurable benchmark bands per role/template and record the rubric
   version used for each report.
4. **Adverse-action human workflow.** Enforce that no rejection/flag is final
   without reviewer acknowledgement and an audit event.
5. **Multilingual interviews.** Make language explicit in templates, ASR/TTS,
   and reports; do not claim 140+ languages until each supported language is
   tested.
6. **ATS integration boundary.** Define a narrow candidate/interview sync
   interface rather than coupling to one ATS; minimize stored HR data.
7. **Retention and consent operations.** Add candidate-visible recording/
   transcription consent, retention schedules, deletion verification, and
   export controls.
8. **Tenant isolation and scoped credentials.** Required before enterprise use;
   current global-key model is not sufficient.

### Deliberately not building (without legal/ethical review)

- Face/voice identity matching, liveness, deepfake, gaze, emotion, personality,
  or “off-camera help” inference. These are biometric/high-risk processing,
  require explicit consent and a DPIA, and are not necessary for the core
  interview product. Do not add them merely for competitive parity.
- A candidate marketplace or post-hire tutoring product inside this repository.

### Competitive conclusions

- Vendor A's differentiation is the **connected hiring loop** (sourcing →
  outreach/scheduling → interview/proctoring → offer/onboarding) and enterprise
  compliance packaging, not the interview engine alone.
- PyInterviewBot already differentiates on **self-hosted voice**, **evidence-
  linked reports**, **recruiter priorities/red flags**, **human review**, and
  **editable legal-compliance policy**.
- The highest-value non-proctoring gaps are scheduling workflow, email, role
  benchmarks/scorecards, multilingual support, ATS boundaries, and tenant
  isolation.
- Proctoring is a legal/privacy product decision, not an engineering backlog
  item. Mark it blocked until consent, DPIA, and jurisdiction review exist.
