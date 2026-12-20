# ADR-0006: Build the Teams adapter on supported Microsoft APIs

- **Status:** Accepted
- **Date:** 2026-12-19
- **Deciders:** PyInterviewBot maintainers

## Context

Rusty Teams offers many Teams features in Rust, but all of them use tokens taken
from a signed-in browser tab. That cannot run unattended for several tenants and
would put user session tokens on a server. See
[the audit](../RUSTY_TEAMS_AUDIT.md).

## Decision

1. `teams-adapter` uses Graph application permissions and Bot Framework only.
   Three small upstream pieces are adapted, and no upstream crate is linked.
2. The adapter knows Microsoft; ai-service owns interviews. They meet in the
   `InterviewHost` trait and the provider-neutral `MeetingTranscript`.
3. A meeting held by people is a normal session in `observed` mode, graded by the
   existing scorer. There is no second interview model.
4. Each connection has its own Microsoft app, gateway key and ai-service key.
5. Webhooks and slow work go through a durable job queue with deduplication,
   retries and dead letters. Polling covers lost webhooks.
6. Speakers are matched on positive evidence only, and unknown speech is not
   graded.
7. Live participation is not attempted. `MeetingMediaTransport` is the contract
   for a later implementation.

## Consequences

- Each tenant needs an admin to grant permissions and an access policy.
- Transcripts arrive after the meeting, and only if Teams transcription was on.
- A live media bot would be a separate .NET service on Windows in Azure, plus a
  compliance recording solution.
