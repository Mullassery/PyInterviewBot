# Security and privacy model — current state

Last reviewed: 2026-10-28. This complements `SECURITY.md` (reporting and known
gaps) and `docs/CAPABILITY_MATRIX.md` (provider/licence boundaries). Workflow
artifact identity and promotion controls are detailed in
[`docs/WORKFLOWS.md`](WORKFLOWS.md).

## Assets

- Candidate audio in transit, transcripts, evidence, reports, reviewer notes.
- Workflow drafts, immutable artifacts, sandbox evidence, approvals, deployment
  history, and production binding fingerprints.
- Provider credentials: `PYINTERVIEWBOT_API_KEY`,
  `PYINTERVIEWBOT_PRINCIPALS`, `GATEWAY_API_KEY`, `AI_SERVICE_API_KEY`,
  `MANAGED_CALL_API_KEY`, `MANAGED_CALL_WEBHOOK_SECRET`.
- Model files, workflow data, interview data, and the separate Rust call-state
  SQLite database.

## Trust boundaries

1. **Candidate browser → Rust gateway**: untrusted WebSocket input, including
   malformed/oversized binary frames and reconnects.
2. **Gateway → ai-service**: authenticated HTTP; the gateway may only send
   normalized operation fields. The gateway forwards one ai-service key, whose
   principal subject must match the workflow owner, so one gateway process
   serves one tenant.
3. **ai-service → model/provider**: local model processes or optional HTTP
   services. Transcripts/model outputs are untrusted input to evaluation.
4. **Recruiter client → ai-service**: privileged transcript/evidence/report
   access, scoped by the tenant principal key entered at runtime and kept in
   `sessionStorage`.
5. **Workflow author/approver/deployer → ai-service**: privileged artifact and
   production-control access; workflow roles and ownership are enforced
   independently of gateway transport auth.
6. **Optional managed-call provider → service webhook**: unauthenticated unless
   the operator configures a Bearer/HMAC credential and verifies it.

## Implemented controls

| Risk | Control |
|---|---|
| Unauthenticated API access | API key (`X-API-Key` or Bearer) or loopback-only fail-closed; `/health` exempt |
| Session-turn access | Per-session token returned at creation, hash stored at rest, forwarded by the gateway; optional enforcement; never replaces tenant matching |
| Tenant isolation | `PYINTERVIEWBOT_PRINCIPALS` subject owns sessions, channel mappings, compliance policy, and audit; cross-tenant IDs return `404`; legacy key is rejected on tenant routes |
| Legacy data migration | Routed sessions inherit workflow ownership; remaining sessions and channel mappings use `PYINTERVIEWBOT_LEGACY_SESSION_OWNER` / `PYINTERVIEWBOT_API_KEY_SUBJECT` / loopback fallback |
| Request flooding | In-process sliding-window limiter per API key/IP; `/health` exempt |
| Gateway-to-ai auth break | Gateway forwards `AI_SERVICE_API_KEY`/`PYINTERVIEWBOT_API_KEY`; tested |
| Oversized audio / memory growth | Per-turn byte cap, WebSocket frame/message cap, `/asr/transcribe` 413 limit |
| Cross-origin browser reads | Configurable CORS allowlist; no wildcard default |
| Session deletion/retention | `DELETE /sessions/{id}` removes transcript, evidence, reviews |
| PII in reports | Reports contain transcript quotes and rubric evidence only; interview-flow audio is not persisted |
| Unsafe interview questions | Editable compliance policy blocks protected-characteristic/legal-risk patterns and replaces unsafe generated questions |
| Red-flag interpretation | Flags are evidence/process signals only; no dishonesty, personality, or suitability inference |
| Native studio recording | Explicit caller action only; in-memory, size-bounded, clearable, and dropped on session close |
| Channel media downloads | HTTPS + Twilio host allowlist, no userinfo, 10 MiB cap, Basic auth |
| Calendar credentials | Server-side access/refresh tokens only; never returned by the API |
| Biased scoring | Report policy excludes accent, attractiveness, emotion, personality, protected traits; human review required |
| Provider secrets in browser | Provider calls are server-side only; the managed-call client reads its private key on the server |
| Webhook spoofing | Constant-time provider signature checks (Twilio HMAC-SHA1; managed-call Bearer/HMAC) |
| Prompt/model output treating as truth | Evidence notes flagged as model inference; transcript quotes are the observed evidence |
| Unknown provider misconfiguration | Registry fails closed with a clear error |
| Workflow authorization | Principal map plus owner checks and `author`/`approver`/`deployer`/`admin` roles; no client-chosen owner |
| Workflow artifact tampering | Immutable versions with canonical SHA-256 verification; strict schemas reject unknown fields |
| Approval shortcuts | Approval must reference a passing test run and hash; requester cannot self-approve; assigned approver must be the decider |
| Promoting untested artifacts | Promotion requires the exact tested and approved hash plus a capability-compatible production binding |
| Sandbox escaping | Sandbox binding is fixed to mock `llm`/`asr`/`tts`; policy tests forbid external side effects/network |
| Production binding drift | Binding fingerprint is persisted; rollback rejects a target made under a different binding or when binding config is unavailable |
| Failed secret handling | Artifacts and deployment records store no provider credentials; only provider names and a binding fingerprint |

### Microsoft Teams

- Each connection has its own Microsoft app, gateway key and ai-service key. The
  bearer key selects the connection, Teams routes have no open mode, and another
  connection's IDs return 404.
- Tokens come from client credentials and stay in memory. No browser or user
  session token is used. Secrets have a redacted `Debug` and cannot be serialized.
- Tokens go only to the configured Graph host; redirects are off and paging links
  to other hosts are refused. Endpoints must use `https`, except on loopback.
- Graph notifications need a known subscription, its random `clientState`
  (compared in constant time) and the right tenant. They trigger a fetch and are
  never used as data.
- Bot requests need a valid signature from Microsoft's keys, with the issuer,
  audience, expiry, channel endorsement, `serviceUrl` and tenant checked.
- Duplicate deliveries run once. Message text is removed from the queue after use,
  except in dead letters, where it stays until a retry succeeds or `TEAMS_RETENTION_DAYS` passes.
- Transcripts need recorded consent. Withdrawal purges them and their grades.
- The audit log records scheduling, consent, delivery, deletion and dead letters,
  without message or transcript text.

## Open risks

- **Calendar and mail permissions granted in Entra are tenant-wide.** The setup
  script grants them in Exchange for the organizer's mailbox only
  ([`TEAMS.md`](TEAMS.md#1-prepare-the-tenant)); an extra Entra grant undoes that.
- **Consent given through the API is the caller's statement**; only `consent yes`
  in the bot chat comes from the candidate's account.
- **Teams data at rest is not encrypted** by this project, like its other SQLite
  files. Deleting an interview does not remove a dead-lettered bot message, so set
  `TEAMS_RETENTION_DAYS`.
- **A Teams display name is self-chosen.** Name-only matches are flagged, not
  blocked.

- No TLS/WSS termination in this repo. Run behind a trusted reverse proxy.
- Tenant identities are bearer keys in a process-wide JSON map. There is no
  per-user login, key rotation API, revocation feed, or scoped recruiter
  credential beyond choosing a principal key. Any holder of a tenant's key has
  that tenant's full access; `admin` holders can cross tenants by design.
- Live workflow routing is opt-in per session. A supplied `workflow_id` is
  resolved against an active production deployment and pinned only when the
  workflow owner matches the tenant (or the caller is `admin`); an omitted ID
  leaves the legacy template path unchanged. The gateway must run with the
  workflow owner's principal key and one process per tenant.
- Workflow and AI audit cover lifecycle mutations and session starts, not
  reads or turns, and rely on SQLite file permissions and backups for tamper
  resistance. Automated audit retention and an operator audit UI are pending.
- Migration ownership is deterministic, not interactive. Old sessions and
  channel mappings assigned to the fallback owner cannot be recovered by another
  tenant without an operator data correction.
- Rate limiting is per-process only. Add a shared proxy/gateway limit and
  quotas before network deployment.
- The interview WebSocket flow does not record audio. The native studio has an
  explicit in-memory recording API with clear/session-close deletion, but no
  disk retention policy or consent UI for that endpoint yet.
- No SSRF-heavy URL fetching in the current paths; managed-call base URLs are
  operator-configured. Do not let candidates supply provider URLs.
- The canonical call DB (`GATEWAY_CALL_DB_PATH`) is a separate SQLite store with
  one writer, the gateway. Restrict filesystem permissions to the gateway user;
  do not share it over a network filesystem or open it from Python. Backups
  contain call metadata and provider call IDs, not provider secrets or media.
- `/calls` uses the gateway API key. Twilio status/inbound webhooks use request
  signature verification; managed-call webhooks require Bearer/HMAC
  verification and fail closed without a configured secret. Do not expose raw
  call state to the candidate client.
- `pip-audit` now reports no known vulnerabilities; CI runs dependency audits.
- The gateway audit trail covers provider/scheduler/calendar/webhook actions.
  AI-service review, deletion, and report-export endpoints now append actor and
  target records to `ai_audit_events`; broader reads, retention, and operator
  access are still pending.
- The live managed-call path is not exercised in CI; contract tests use a
  deterministic mock transport only.
- Model licences and terms are not enforced in code; operators must verify
  weights before deployment.

## Required before remote deployment

1. TLS/WSS termination and strict network policy.
2. Principal key lifecycle: issuance, rotation, revocation, and per-tenant
   credential management for recruiter/gateway deployments.
3. Rate limits, request quotas, audit retention, and audit coverage for
   report/summary reads and turns beyond the current start/review/delete/export
   events.
4. A documented retention policy and consent flow, including whether audio is
   ever enabled.
5. Legal/privacy review for the target jurisdiction and a bias/validation study
   before any employment decision support.
