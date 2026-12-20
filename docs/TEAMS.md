# Microsoft Teams

PyInterviewBot can schedule Teams interviews, remind candidates, run text
interviews in Teams chat, and turn a meeting's transcript into an
evidence-linked report. It cannot join or listen to a meeting.

**Nothing here has run against a real Microsoft 365 tenant.** Do not call it
production-ready until you have completed the
[live validation](#live-validation) below.

| Capability | Simulated tests | Sandbox tenant | Live tenant |
|---|---|---|---|
| Schedule, move, cancel; calendar invitation | Passed | Not run | Not run |
| Take over changes made in Outlook | Passed | Not run | Not run |
| Email and chat reminders, messages to the candidate | Passed | Not run | Not run |
| Interview in a one-to-one bot chat | Passed | Not run | Not run |
| Transcript to evidence to report | Passed | Not run | Not run |
| Speaker matching with attendance reports | Passed | Not run | Not run |
| Graph webhooks and subscription renewal | Passed | Not run | Not run |
| Live call start and end events | Code only; payload shape unverified | Not run | Not run |
| Live roster during the meeting | Not implemented; needs encrypted notifications | – | – |
| Joining a meeting, live audio | [Blocked](RUSTY_TEAMS_AUDIT.md) | – | – |

"Simulated" means our tests play Microsoft's part, based on its documentation.
They show that our side does what we intended, not that Microsoft agrees.

On 2026-12-20 `teams-check` ran against Microsoft's public servers. The bot's
signing keys load and work, and a sign-in with made-up credentials is refused and
explained correctly. Nothing that needs a tenant has been tried.

## Which kind of interview to use

| Interview | Use | Status |
|---|---|---|
| AI interviews by voice | PyInterviewBot's [web interview](../README.md), not Teams | Works locally. Before remote candidates use it, it needs HTTPS and the other safeguards in [`SECURITY.md`](../SECURITY.md) |
| People hold a Teams meeting, AI grades the transcript | This adapter | Simulated tests only |
| AI interviews by text in Teams chat | This adapter, for people in a tenant that has the bot | Simulated tests only. Outside candidates often cannot reach the bot |
| AI joins a Teams call and speaks | Not possible now | Needs a separate .NET service on Windows in Azure |

**Rusty Teams is not a good base for interviews.** It is an unofficial desktop
client for one signed-in person. This adapter uses Microsoft's official APIs and
only three small pieces of its code. See
[the reasons](RUSTY_TEAMS_AUDIT.md#is-rusty-teams-good-for-interviews).

**A personal Microsoft account is not enough.** The adapter needs a Microsoft 365
work or school tenant and an administrator who approves it.

## How it works

```
caller ── gateway /channels/teams ── teams-adapter ── Microsoft Graph, Bot Framework
                                          │  jobs, subscriptions, meeting ↔ interview
                                          ▼
                             ai-service /channels/teams/…
                      sessions, transcripts, evidence, reports
```

A meeting interview is an ordinary session in **observed** mode: people ask the
questions, and the agent asks none. A chat interview is an ordinary
**conducted** session, like WhatsApp text.

After the meeting the adapter waits 15 minutes, then looks for a transcript. If
there is none it looks again after 1, 4 and 24 more hours. Webhooks make this
faster but are not needed.

### Speakers

A speaker is the candidate only if their Teams name belongs to an attendee who
signed in with the candidate's email (high confidence), or matches the
candidate's name when no email is known (medium, flagged in the report). Two
people with one name, unexpected accounts and unnamed speakers stay
**unidentified** and are not graded. Nobody is matched by elimination.

A recruiter can settle it. The answers are then graded again:

```bash
curl -X PUT http://127.0.0.1:8000/sessions/$SESSION/speakers \
  -H "X-API-Key: $TENANT_KEY" -H "Content-Type: application/json" \
  -d '{"label":"Guest 1","role":"candidate"}'
```

### What the report says when something is missing

| Flag | Meaning |
|---|---|
| `transcript_pending`, `scoring_in_progress` | Not finished yet |
| `transcript_unavailable` | With the reason: no permission, turned off in the tenant, names hidden, none found, empty, no consent, cancelled, unreadable |
| `transcript_starts_late`, `transcript_ends_early`, `transcript_malformed_cues` | Part of the meeting is missing |
| `transcript_coverage_unverified` | No attendance report, so gaps cannot be ruled out |
| `speakers_unidentified`, `candidate_matched_by_name`, `no_candidate_speech` | Check who was speaking |
| `evidence_changed_after_review` | Review again |

Each citation has a `meeting_source` with the transcript ID and the start and
end time of the words it quotes.

## Configuration

`TEAMS_CONNECTIONS` (JSON) or `TEAMS_CONNECTIONS_FILE` lists one connection per
customer tenant. Secrets are named, not written, in it.

```json
[{
  "id": "contoso",
  "tenant_id": "11111111-2222-3333-4444-555555555555",
  "client_id": "app-registration-id",
  "client_secret_env": "CONTOSO_TEAMS_SECRET",
  "organizer_user_id": "object ID of the mailbox that owns the meetings",
  "organizer_email": "interviews@contoso.com",
  "organizer_name": "Contoso Interviews",
  "gateway_api_key_env": "CONTOSO_GATEWAY_KEY",
  "ai_service_api_key_env": "CONTOSO_AI_KEY",
  "bot": {"app_id": "bot-app-id", "app_secret_env": "CONTOSO_BOT_SECRET"}
}]
```

`tenant_id` must be the tenant GUID, because webhooks are checked against it.
`bot` is optional, and serves users of `tenant_id` unless `allowed_tenants`
lists others.

| Variable | Default | Purpose |
|---|---|---|
| `TEAMS_PUBLIC_BASE_URL` | none | Public `https` origin. Turns on Graph webhooks |
| `TEAMS_DB_PATH` | `data/teams.db` | Adapter state |
| `TEAMS_RETENTION_DAYS` | keep | Deletes adapter records this long after the interview |
| `TEAMS_GRAPH_BASE_URL`, `TEAMS_LOGIN_BASE_URL`, `TEAMS_BOT_OPENID_URL` | Microsoft | National clouds and tests |

A mistake in this configuration turns Teams off with an error in the log. Other
channels keep running.

## API

Send the connection's gateway key as `Authorization: Bearer`. The key decides
the tenant; there is no open mode.

| Route | Use |
|---|---|
| `POST /channels/teams/meetings` | Schedule. Repeat with the same `external_id` to finish a failed attempt |
| `POST /channels/teams/chats` | Create a chat interview and get its link code |
| `GET`, `DELETE /channels/teams/interviews/{id}` | Read; delete here and in ai-service |
| `PUT …/{id}/time`, `POST …/{id}/cancel` | Move, cancel |
| `PUT …/{id}/consent` | `{"granted": true}` or `false` |
| `POST …/{id}/messages` | Message the candidate: chat if linked, else email |
| `GET /channels/teams/health` | Subscriptions, job counts, oldest waiting job |
| `GET /channels/teams/dead-letters`, `POST …/{id}/retry` | Work that gave up |

```bash
curl -X POST http://127.0.0.1:8787/channels/teams/meetings \
  -H "Authorization: Bearer $CONTOSO_GATEWAY_KEY" -H "Content-Type: application/json" \
  -d '{"external_id":"req-42","subject":"Backend interview",
       "start":"2027-01-12T10:00:00Z","end":"2027-01-12T10:45:00Z",
       "candidate":{"email":"priya@example.com","name":"Priya Shah"},
       "interviewers":[{"email":"dana@contoso.com","name":"Dana Lee"}],
       "template_id":"rag_architect"}'
```

With a bot configured, the response has a `link_code`. Give it only to the
candidate: whoever sends it to the bot becomes the candidate's chat.

## Consent, recording and deletion

- PyInterviewBot never starts a recording or transcription. An interviewer or a
  tenant policy must turn on transcription in Teams.
- A transcript is fetched only after consent is recorded, through the API or by
  the candidate sending `consent yes` to the bot. A chat interview asks its first
  question only then.
- Withdrawing consent removes the transcript, grades and reviews. Delivered
  webhooks, exports and Microsoft's own copies are outside its reach.
- `TEAMS_RETENTION_DAYS` covers the adapter's records. Transcripts and evidence
  live in ai-service and go when the interview or session is deleted.

## Live validation

Use a test tenant first (sandbox), then the real one. Record the date, tenant
type and result of each step, and only then change the table at the top.

### 1. Prepare the tenant

You need a Microsoft 365 work or school tenant, an administrator, a mailbox with a
Teams licence to own the interviews, and
[PowerShell 7](https://learn.microsoft.com/powershell/scripting/install/installing-powershell)
with four Microsoft modules:

```powershell
Install-Module Microsoft.Graph.Applications, Microsoft.Graph.Users, ExchangeOnlineManagement, MicrosoftTeams -Scope CurrentUser
```

The administrator runs each step as its own command and signs in to Microsoft in
the browser. Each step says what it will change and waits for `yes`.

```bash
pwsh scripts/teams_setup.ps1 -Step Entra -Organizer interviews@contoso.com
```

```bash
pwsh scripts/teams_setup.ps1 -Step Exchange
```

```bash
pwsh scripts/teams_setup.ps1 -Step Teams
```

| Step | Result |
|---|---|
| Entra | An app with `OnlineMeetings.Read.All`, `OnlineMeetingTranscript.Read.All` and `OnlineMeetingArtifact.Read.All`, and a secret |
| Exchange | Calendar and mail access to the organizer's mailbox only. Do not also grant `Calendars.ReadWrite` or `Mail.Send` in Entra: that opens every mailbox |
| Teams | Access to the organizer's meetings |

This writes `teams.json` and `teams.env`, which git ignores. `teams.env` holds
secrets. Set its `…_AI_KEY` to an ai-service key. The script follows Microsoft's
documentation but **has not been run yet**.

### 2. Check the connection

```bash
set -a; source teams.env; set +a; cargo run -p teams-adapter --bin teams-check -- main
```

This changes nothing. To test with a real meeting, add `--write`: it books, moves
and removes one meeting and emails the organizer. `--invite you@example.com` also
sends that address an invitation and a cancellation. Each failure comes with its
likely cause. New permissions can take up to 2 hours to work.

### 3. Add the chat bot (optional)

1. Create an Azure Bot as *single tenant* with the existing app ID from
   `teams.json`. Set its endpoint to
   `https://<public host>/channels/teams/bot/<connection id>` and add the Microsoft
   Teams channel.
2. Add `"bot": {"app_id": "<app ID>", "app_secret_env": "<same name as client_secret_env>"}`
   to `teams.json`.
3. Build the app package and upload it in Teams under **Apps > Manage your apps**:

   ```bash
   python3 scripts/teams_app_package.py --app-id <app ID> --developer "Contoso" --website https://contoso.com --privacy https://contoso.com/privacy --terms https://contoso.com/terms
   ```

Only people in a tenant that has the app can message the bot. Outside candidates
still get calendar invitations and email.

### 4. Validate the features

Start both services with the same settings. With `TEAMS_PUBLIC_BASE_URL` set,
`health` should show the `events` and `transcripts` subscriptions as active.

| # | Do this | Expect |
|---|---|---|
| 1 | Schedule an interview | One invitation with a Teams link. Repeating the request adds none |
| 2 | Accept as the candidate, then move the meeting in Outlook | `candidate_response` is `accepted`; the new time appears; reminders follow it |
| 3 | Cancel a second interview | Cancellation arrives; no reminder is sent |
| 4 | Hold a meeting with transcription, without consent | Nothing is fetched; the report says consent is missing |
| 5 | Record consent | Transcript in the report; quotes and times match the Teams transcript |
| 6 | Join as a signed-in user, then as an anonymous guest | High confidence; then medium or unidentified, never wrong |
| 7 | Start transcription late in a meeting | `transcript_starts_late` |
| 8 | Turn off transcript access or speaker names in the tenant | The matching reason in the report and an entry in `dead-letters` |
| 9 | Hold a chat interview; send one message twice | Questions arrive in order; no answer counts twice |
| 10 | Withdraw consent, then delete | The transcript goes, then the session |
| 11 | Use one connection's key on another's interview | 404 |
| 12 | Leave it running for 3 days | Subscriptions stay active |
| 13 | Look at stored `call_event` jobs and the meeting status during a call | Confirms or corrects the unverified payload shape |

## Tests

```bash
cargo test -p teams-adapter
```

```bash
cargo build -p gateway && ai-service/.venv/bin/python scripts/teams_simulation.py
```

The second command runs the real gateway and ai-service with simulated
Microsoft endpoints, from scheduling to deletion. It needs the ai-service
environment, created by `uv sync` in `ai-service/`.

## Known limits

- One gateway process per `teams.db`. Two would need a shared store.
- A reminder can arrive twice if Microsoft accepts an email but the answer is
  lost, because Graph cannot deduplicate mail.
- Every candidate turn is graded with its own model call. A talkative meeting
  costs more than a conducted interview.
- A short interjection by someone else splits an answer into two turns.
- The link code proves that someone has the code, not who they are.
