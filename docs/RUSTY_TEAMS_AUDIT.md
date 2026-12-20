# Rusty Teams audit

Audited 2026-12-19, before any integration code was written. Upstream:
`danieldaeschle/rusty-teams` at `96e0d8b6b8d0642866dfaac153aa0a132da899c3`
(workspace version 0.11.0, MIT). Method: source reading and Microsoft Learn.
Nothing was run against a live Teams tenant.

## Conclusion

No Rusty Teams crate can be a dependency of the gateway. It is a desktop client
that acts as a signed-in person. Every request to Teams goes through
`crates/session`, which drives a real browser tab and uses the Teams web app's
own tokens. A server has no such tab, and using one would put a person's browser
session behind an automated service.

PyInterviewBot instead gets a small adapter (`teams-adapter/`) that calls
documented Microsoft Graph and Bot Connector APIs with its own app registration.
Three small pieces of upstream logic are adapted into it; see
[`THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md).

## Is Rusty Teams good for interviews?

**No.** It is a desktop Teams client for a person, not a service that can run
interviews. This comes from its source and README; the app was not run.

| Interviews need | Rusty Teams |
|---|---|
| An AI that works unattended | No. It borrows the tokens of a person's browser session |
| Reliable calls | No. Its README calls them "still unstable" and warns of dropped audio, failed joins and crashes |
| Stable interfaces | No. It is unofficial and relies on private Microsoft web APIs that can change at any time |
| Separate customers | No. It stores one person's data, and an admin cannot limit its access per customer |
| Approved recording and consent | No. It does not use Microsoft's supported route for bots that record or transcribe |

A human interviewer could use it as a personal Teams app, but the official app is
safer for a real interview.

PyInterviewBot's own `teams-adapter` is a different thing: it uses official APIs.
[`TEAMS.md`](TEAMS.md#which-kind-of-interview-to-use) says which kinds of interview
it suits.

## Why `session` decides everything

- `session/src/session.rs` attaches to a Chrome DevTools endpoint
  (`http://127.0.0.1:9222`) or an embedded webview and evaluates `fetch.js` in
  the signed-in page. With `native_http` it copies the bearer token out of the
  page and calls from Rust.
- Upstream ADR 0003 states the goal: sign in "without an app registration".
- Tokens belong to first-party Microsoft clients, not to this product. They carry
  a person's whole Teams access, cannot be scoped per tenant by an admin, and
  follow the browser's sign-in state.

## Crate by crate

| Crate | Depends on | Direct reuse | Adaptable | Server-safe | Finding |
|---|---|---|---|---|---|
| `graph` | `session` | No | Ideas only | No | Documented Graph URLs, but delegated `/me` calls through the browser session. The rule of refusing to follow a paging link to another host is adapted. |
| `chatsvc` | `session` | No | Two pure functions | No | Mostly undocumented hosts (`teams.cloud.microsoft/api/chatsvc`, `/api/mt`, `/api/csa`, Trouter). `calendar/schedule.rs` builds documented Graph event bodies. `transcripts.rs` reads transcripts through SharePoint `_api/v2.1` media endpoints, not the Graph transcript API. |
| `session` | Browser, CDP | No | No | **Must not be used** | Extracts browser-session tokens. |
| `calling` | `session`, `chatsvc`, `libwebrtc`, `cpal`, `nokhwa` | No | No | **Must not be used** | See "Live participation". |
| `store` | SQLite, OS keyring | No | No | No | Single-user desktop cache in the user data folder. No tenant column. `keyring` needs a desktop session. |
| `mcp` | `store` | No | No | No | Local agent server over the desktop client's chats; a person confirms each send. Unrelated to interviews. |

`graph`, `chatsvc`, `session`, `calling`, `store` and `mcp` do not link the GPUI
interface itself (`app`, `app-state`, `app-base`, `app-call-model` and
`app-ui-kit` do), so desktop coupling comes from the browser session, audio
devices, keyring and user folders. The workspace is also unpublished
(`publish = false`), uses edition 2024 and patches vendored crates, which a Git
dependency would not inherit.

## Undocumented APIs

Upstream lists its own in `docs/research/internal-endpoints.md` and its README
says they "can change at any time". None are used here:

- chat service, CSA and MT (`teams.cloud.microsoft/api/...`)
- Trouter push (`registrar/prod/V2/registrations`, `*.trouter.teams.microsoft.com`)
- call signaling, relay grants and the captions/recording bot
- SharePoint `_api/v2.1/.../media/transcripts`

## Supported replacement for each need

| Need | Supported route | Limits |
|---|---|---|
| Schedule, reschedule, cancel | Graph calendar events, app permission `Calendars.ReadWrite` | Organizer mailbox required. Calendar-backed events are needed for transcripts; standalone `onlineMeetings` are not supported for them. |
| Invitations | Attendees on the calendar event | Exchange sends them |
| Reminders | Graph `sendMail`, app permission `Mail.Send` | |
| Chat messages | Bot Framework bot | Graph app-only chat sending is for migration only. Needs a bot registration that the candidate can reach; many tenants block external users. |
| Transcripts | Graph `callTranscript`, `OnlineMeetingTranscript.Read.All` | Needs a Teams application access policy. Tenant admins can disable transcripts or speaker names. |
| Participants | Graph attendance reports, `OnlineMeetingArtifact.Read.All` | Available after the meeting. Guests often have no email. |
| Call started/ended | Graph `meetingCallEvents`, `OnlineMeetings.Read.All` | Roster contents need encrypted notifications, which are not implemented. |

## Live participation

**Not implemented. Rusty Teams calling cannot support a server-side interviewer.**

| Question | Finding |
|---|---|
| Meeting join | Upstream joins through private Teams signaling as the signed-in person. Supported bot joining uses Graph cloud communications. |
| Authentication | Upstream needs browser tokens for several first-party scopes. A bot needs `Calls.JoinGroupCall.All` (or `...AsGuest.All`) and `Calls.AccessMedia.All` with admin consent. |
| Lobby | Upstream waits in the lobby as a person would. Lobby behavior for a bot was not confirmed in the documentation read; it must be tested. |
| Audio capture and playback | Upstream uses `cpal` devices and a patched native `libwebrtc`. A supported bot uses `Microsoft.Graph.Communications.Calls.Media`. |
| Bidirectional media | Microsoft supports raw media for bots only in C#/.NET; production hosts must be Windows Server in Azure with a public IP per VM. Rust on Linux or macOS is outside that. |
| Codec | Upstream negotiates Opus 48 kHz. This gateway uses PCM16 at 16 kHz in and 22.05 kHz out, so resampling would be needed. |
| Buffering and latency | Not measured: no supported transport exists to measure. |
| Participant identity | Upstream reads a private roster. The supported media path has its own participant API. |
| Disconnect and reconnect | Upstream has recovery code tied to private signaling; its README calls calls "still unstable". |
| Legal | Graph terms bar using these APIs to record or persist media, or data derived from it, until `updateRecordingStatus` succeeds, which relies on the policy-based recording solution. A live transcript is derived data. Consent law also applies. |

**Exact blocker:** raw Teams meeting audio for a bot requires Microsoft's .NET
media library on Windows Server in Azure, plus admin-granted media permissions
and a recording-status flow. This repository has none of these.

**Path forward:** a separate .NET media worker that implements the
`MeetingMediaTransport` contract in `interview-domain/src/media.rs`. The contract
is provider-neutral, and the only implementation today refuses to join and gives
the reason.

## PyInterviewBot findings

- `gateway/src/calendar.rs` already creates Outlook events with
  `teamsForBusiness`, but nothing links the event to an interview session, and it
  cannot update or cancel.
- `channel_sessions` and `channel_events` in ai-service already give durable,
  tenant-scoped mapping and deduplication for the `teams` channel. The adapter
  uses them and adds no second session store.
- `agent.start_session` always writes an opening AI question to the transcript.
  For a human-led Teams meeting that line was never spoken, so such sessions need
  an "observed" mode that does not write it.
- `TranscriptSegment` knew only `ai` and `candidate`, with no time or human
  interviewer.
- `docs/CAPABILITY_MATRIX.md` and `docs/CALL_STATE.md` claimed Teams "meeting
  join: yes". The code says no, and the code is right.
- `scheduler::dispatch` rejected every action, calendar events included, unless
  Twilio was configured. Fixed separately after the Teams work; Teams reminders use
  the adapter's own queue.
- The gateway holds one ai-service key per process, so one process served one
  tenant. Teams connections each carry their own key.

## Baseline before changes

Rust 103 passed, Python 211 passed, `cargo fmt`, `clippy -D warnings` and `ruff`
clean.
