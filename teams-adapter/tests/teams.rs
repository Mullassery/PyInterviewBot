//! End-to-end adapter tests against simulated Microsoft endpoints. They prove
//! our side of the contract, not Microsoft's.

use std::collections::HashMap;
use std::sync::{Arc, Mutex};

use aws_lc_rs::{
    rand::SystemRandom,
    rsa::{KeyPair, KeySize, PublicKeyComponents},
    signature::{KeyPair as _, RSA_PKCS1_SHA256},
};
use axum::{
    body::Bytes,
    extract::State,
    http::{HeaderMap, Method, StatusCode, Uri},
    response::{IntoResponse, Response},
    Json, Router,
};
use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine};
use chrono::{DateTime, Duration, Utc};
use interview_domain::meeting::{
    MeetingTranscript, SpeakerRole, TranscriptIssue, TranscriptUnavailable,
};
use serde_json::{json, Value};
use teams_adapter::bot::BotRejection;
use teams_adapter::check::{self, Check, Outcome};
use teams_adapter::config::TeamsConfig;
use teams_adapter::host::{
    HostError, HostFuture, InterviewHost, Reply, SessionRequest, SessionStarted,
};
use teams_adapter::service::{ChatRequest, MeetingRequest, TeamsError, TeamsService};
use teams_adapter::store::{Consent, Status, TeamsStore};

const VTT: &str =
    "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\n<v Dana Lee>What did you build?</v>\n\n\
00:00:04.000 --> 00:00:09.000\n<v Priya Shah>I built the retry queue.</v>\n\n\
00:00:10.000 --> 00:00:11.000\n<v Sam>Hello.</v>";

#[derive(Default)]
struct Microsoft {
    calls: Vec<(String, String, Value)>,
    /// Canned failures by path fragment, used once each.
    fail: Vec<(&'static str, u16, Value)>,
    event: Value,
    transcripts: Vec<Value>,
    vtt: String,
    attendance: bool,
    jwks: Value,
    base: String,
    attendance_start: Option<DateTime<Utc>>,
    /// Replaces the plain test token.
    token: Option<String>,
}

type Shared = Arc<Mutex<Microsoft>>;

async fn microsoft(
    State(state): State<Shared>,
    method: Method,
    uri: Uri,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    let path = urlencoding::decode(&uri.to_string()).unwrap().into_owned();
    let body: Value = serde_json::from_slice(&body)
        .unwrap_or_else(|_| json!(String::from_utf8_lossy(&body).into_owned()));
    let mut ms = state.lock().unwrap();
    ms.calls
        .push((method.to_string(), path.clone(), body.clone()));
    if let Some(at) = ms.fail.iter().position(|(part, ..)| path.contains(part)) {
        let (_, status, body) = ms.fail.remove(at);
        return (
            StatusCode::from_u16(status).unwrap(),
            [("retry-after", "0")],
            Json(body),
        )
            .into_response();
    }
    if path.contains("/oauth2/v2.0/token") {
        let token = ms.token.as_deref().unwrap_or("graph-token");
        return Json(json!({"access_token": token, "expires_in": 3600})).into_response();
    }
    if path.contains("openid") {
        return Json(json!({"jwks_uri": format!("{}/keys", ms.base)})).into_response();
    }
    if path.ends_with("/keys") {
        return Json(ms.jwks.clone()).into_response();
    }
    let expected = format!("Bearer {}", ms.token.as_deref().unwrap_or("graph-token"));
    if headers.get("authorization").map(|v| v.as_bytes()) != Some(expected.as_bytes()) {
        return StatusCode::UNAUTHORIZED.into_response();
    }
    if path.contains("/v3/conversations/") {
        return Json(json!({"id": "sent"})).into_response();
    }
    if path.ends_with("/events") && method == Method::POST {
        // Graph returns the first event again for a repeated transactionId.
        if ms.event.is_null() {
            ms.event = json!({
                "id": "event-1", "start": body["start"], "end": body["end"],
                "isCancelled": false, "attendees": [],
                "onlineMeeting": {"joinUrl": "https://teams.example/join/1"},
            });
        }
        return (StatusCode::CREATED, Json(ms.event.clone())).into_response();
    }
    if path.ends_with("/cancel") {
        ms.event["isCancelled"] = json!(true);
        return StatusCode::ACCEPTED.into_response();
    }
    if path.contains("/events?$top=1") {
        return Json(json!({"value": []})).into_response();
    }
    if path.contains("/events/") {
        if method == Method::DELETE {
            return StatusCode::NO_CONTENT.into_response();
        }
        if method == Method::PATCH {
            ms.event["start"] = body["start"].clone();
            ms.event["end"] = body["end"].clone();
        }
        return Json(ms.event.clone()).into_response();
    }
    if path.ends_with("/sendMail") {
        return StatusCode::ACCEPTED.into_response();
    }
    if path.contains("onlineMeetings?$filter") {
        return Json(json!({"value": [{"id": "meeting-1"}]})).into_response();
    }
    if path.contains("/content") {
        return ms.vtt.clone().into_response();
    }
    if path.ends_with("/transcripts") {
        return Json(json!({"value": ms.transcripts})).into_response();
    }
    if path.ends_with("/attendanceReports") {
        let reports = if ms.attendance {
            json!([{"id": "r1"}])
        } else {
            json!([])
        };
        return Json(json!({"value": reports})).into_response();
    }
    if path.contains("/attendanceReports/") {
        let start = ms.attendance_start.unwrap();
        let end = start + Duration::minutes(30);
        let person = |name: &str, email: Value| {
            json!({"identity": {"displayName": name}, "emailAddress": email, "role": "Attendee",
                   "attendanceIntervals": [{"joinDateTime": start, "leaveDateTime": end}]})
        };
        return Json(json!({
            "id": "r1", "meetingStartDateTime": start, "meetingEndDateTime": end,
            "attendanceRecords": [
                person("Dana Lee", json!("dana@contoso.com")),
                person("Priya Shah", json!("priya@example.com")),
                person("Sam", Value::Null),
            ],
        }))
        .into_response();
    }
    if path.contains("/subscriptions") {
        return Json(json!({"id": format!("sub-{}", ms.calls.len())})).into_response();
    }
    StatusCode::NOT_FOUND.into_response()
}

#[derive(Default)]
struct Host {
    down: Mutex<bool>,
    sessions: Mutex<Vec<(String, String, bool)>>,
    messages: Mutex<HashMap<String, String>>,
    transcripts: Mutex<Vec<(String, String, MeetingTranscript)>>,
    unavailable: Mutex<Vec<(String, TranscriptUnavailable)>>,
    deleted: Mutex<Vec<String>>,
}

impl Host {
    fn check(&self) -> Result<(), HostError> {
        if *self.down.lock().unwrap() {
            return Err(HostError::Unavailable);
        }
        Ok(())
    }
}

impl InterviewHost for Host {
    fn start<'a>(
        &'a self,
        connection: &'a str,
        request: SessionRequest<'a>,
    ) -> HostFuture<'a, SessionStarted> {
        Box::pin(async move {
            self.check()?;
            self.sessions.lock().unwrap().push((
                connection.into(),
                request.external_id.into(),
                request.observed,
            ));
            Ok(SessionStarted {
                session_id: format!("{connection}-{}", request.external_id),
                question: if request.observed {
                    ""
                } else {
                    "First question?"
                }
                .into(),
            })
        })
    }

    fn message<'a>(
        &'a self,
        _connection: &'a str,
        _external_id: &'a str,
        event_id: &'a str,
        text: &'a str,
    ) -> HostFuture<'a, Reply> {
        Box::pin(async move {
            self.check()?;
            let mut messages = self.messages.lock().unwrap();
            messages
                .entry(event_id.into())
                .or_insert_with(|| text.into());
            Ok(Reply {
                text: "Next question?".into(),
                complete: text == "the end",
            })
        })
    }

    fn deliver_transcript<'a>(
        &'a self,
        connection: &'a str,
        external_id: &'a str,
        transcript: &'a MeetingTranscript,
    ) -> HostFuture<'a, ()> {
        Box::pin(async move {
            self.check()?;
            self.transcripts.lock().unwrap().push((
                connection.into(),
                external_id.into(),
                transcript.clone(),
            ));
            Ok(())
        })
    }

    fn transcript_unavailable<'a>(
        &'a self,
        _connection: &'a str,
        external_id: &'a str,
        reason: TranscriptUnavailable,
    ) -> HostFuture<'a, ()> {
        Box::pin(async move {
            self.unavailable
                .lock()
                .unwrap()
                .push((external_id.into(), reason));
            Ok(())
        })
    }

    fn delete_session<'a>(
        &'a self,
        _connection: &'a str,
        session_id: &'a str,
    ) -> HostFuture<'a, ()> {
        Box::pin(async move {
            self.deleted.lock().unwrap().push(session_id.into());
            Ok(())
        })
    }

    fn audit(&self, _: &str, _: &str, _: &str, _: &str, _: &str) {}
}

struct World {
    config: TeamsConfig,
    ms: Shared,
    host: Arc<Host>,
    service: TeamsService,
}

impl World {
    async fn new() -> Self {
        let ms: Shared = Arc::default();
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let base = format!("http://{}", listener.local_addr().unwrap());
        {
            let mut state = ms.lock().unwrap();
            state.base = base.clone();
            state.vtt = VTT.into();
        }
        let app = Router::new().fallback(microsoft).with_state(ms.clone());
        tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let connection = |id: &str, bot: bool| {
            let mut value = json!({
                "id": id, "tenant_id": format!("tenant-{id}"), "client_id": "app",
                "client_secret_env": "SECRET", "organizer_user_id": format!("organizer-{id}"),
                "organizer_email": "dana@contoso.com", "organizer_name": "Dana Lee",
                "gateway_api_key_env": format!("KEY_{id}"), "ai_service_api_key_env": "SECRET",
            });
            if bot {
                value["bot"] = json!({"app_id": "bot-app", "app_secret_env": "SECRET"});
            }
            value
        };
        let connections = json!([connection("a", true), connection("b", false)]).to_string();
        let config = TeamsConfig::from_lookup(|name| match name {
            "TEAMS_CONNECTIONS" => Some(connections.clone()),
            "SECRET" => Some("shh".into()),
            "KEY_a" => Some("key-a".into()),
            "KEY_b" => Some("key-b".into()),
            "TEAMS_GRAPH_BASE_URL" => Some(format!("{base}/v1.0")),
            "TEAMS_LOGIN_BASE_URL" => Some(base.clone()),
            "TEAMS_BOT_OPENID_URL" => Some(format!("{base}/openid")),
            "TEAMS_PUBLIC_BASE_URL" => Some("https://interviews.example".into()),
            _ => None,
        })
        .unwrap()
        .unwrap();
        let host = Arc::new(Host::default());
        let service = TeamsService::new(
            config.clone(),
            TeamsStore::in_memory().unwrap(),
            host.clone(),
        )
        .unwrap();
        Self {
            config,
            ms,
            host,
            service,
        }
    }

    fn calls(&self, method: &str, part: &str) -> Vec<Value> {
        self.ms
            .lock()
            .unwrap()
            .calls
            .iter()
            .filter(|(m, path, _)| m == method && path.contains(part))
            .map(|(_, _, body)| body.clone())
            .collect()
    }

    fn meeting(&self) -> MeetingRequest {
        let start = Utc::now() + Duration::days(2);
        serde_json::from_value(json!({
            "external_id": "req-1", "subject": "Backend interview",
            "start": start, "end": start + Duration::minutes(30),
            "candidate": {"email": "priya@example.com", "name": "Priya Shah"},
            "reminder_offsets_minutes": [60],
        }))
        .unwrap()
    }

    /// Schedules a meeting that has taken place, with attendance published.
    async fn held_meeting(&self) -> (String, DateTime<Utc>) {
        let request = self.meeting();
        let (start, end) = (request.start, request.end);
        let created = self.service.create_meeting("a", request).await.unwrap();
        let mut ms = self.ms.lock().unwrap();
        ms.attendance = true;
        ms.attendance_start = Some(start);
        ms.transcripts = vec![json!({"id": "t1", "createdDateTime": start, "endDateTime": end})];
        (created.interview.id, end)
    }

    async fn drain(&self, now: DateTime<Utc>) {
        // Jobs can queue more work for "now", which must not fall after `now`.
        while self.service.run_due(now.max(Utc::now()), 20).await > 0 {}
    }
}

#[tokio::test]
async fn scheduling_invites_once_and_reminds_once() {
    let world = World::new().await;
    // The calendar fails once. The retry must not book a second meeting.
    world
        .ms
        .lock()
        .unwrap()
        .fail
        .push(("/events", 400, json!({"error": {"code": "Bad"}})));
    let request = world.meeting();
    let start = request.start;
    assert!(world
        .service
        .create_meeting("a", request.clone())
        .await
        .is_err());
    let first = world
        .service
        .create_meeting("a", request.clone())
        .await
        .unwrap();
    let again = world
        .service
        .create_meeting("a", request.clone())
        .await
        .unwrap();
    assert_eq!(first.interview.id, again.interview.id);
    assert_eq!(first.interview.status, Status::Scheduled);
    assert!(first.link_code.is_some() && again.link_code.is_none());

    let events = world.calls("POST", "/events");
    assert_eq!(events.len(), 2, "one failure, one booking");
    assert_eq!(events[0]["transactionId"], events[1]["transactionId"]);
    assert_eq!(events[1]["isOnlineMeeting"], true);
    assert_eq!(
        events[1]["attendees"][0]["emailAddress"]["address"],
        "priya@example.com"
    );
    assert!(world.host.sessions.lock().unwrap().iter().all(|s| s.2));

    world.drain(Utc::now()).await;
    assert!(world.calls("POST", "/sendMail").is_empty());
    world.drain(start - Duration::minutes(59)).await;
    world.drain(start - Duration::minutes(58)).await;
    assert_eq!(world.calls("POST", "/sendMail").len(), 1);

    let mut other = request;
    other.candidate.email = "someone@example.com".into();
    let conflict = world.service.create_meeting("a", other).await;
    assert!(matches!(conflict, Err(TeamsError::Conflict(_))));
}

#[tokio::test]
async fn moving_or_cancelling_a_meeting_stops_old_reminders() {
    let world = World::new().await;
    let request = world.meeting();
    let start = request.start;
    let id = world
        .service
        .create_meeting("a", request)
        .await
        .unwrap()
        .interview
        .id;
    let later = start + Duration::days(1);
    world
        .service
        .reschedule("a", &id, later, later + Duration::minutes(30))
        .await
        .unwrap();
    world.drain(start - Duration::minutes(59)).await;
    assert!(world.calls("POST", "/sendMail").is_empty(), "old time");

    // Cancelled in Outlook, with no webhook: the reminder itself must notice.
    world.ms.lock().unwrap().event["isCancelled"] = json!(true);
    world.drain(later - Duration::minutes(59)).await;
    assert!(world.calls("POST", "/sendMail").is_empty());
    let detail = world.service.get("a", &id).unwrap();
    assert_eq!(detail.interview.status, Status::Cancelled);
    world.drain(later).await;
    assert_eq!(
        *world.host.unavailable.lock().unwrap(),
        [("req-1".to_string(), TranscriptUnavailable::MeetingCancelled)]
    );
}

#[tokio::test]
async fn a_meeting_moved_in_outlook_still_gets_its_transcript() {
    let world = World::new().await;
    let (id, end) = world.held_meeting().await;
    world.service.set_consent("a", &id, true, "test").unwrap();
    let (start, moved) = (
        end + Duration::days(1),
        end + Duration::days(1) + Duration::minutes(30),
    );
    let listed = {
        let mut ms = world.ms.lock().unwrap();
        let time =
            |t: DateTime<Utc>| json!({"dateTime": t.format("%Y-%m-%dT%H:%M:%S").to_string()});
        ms.event["start"] = time(start);
        ms.event["end"] = time(moved);
        std::mem::take(&mut ms.transcripts)
    };
    world.drain(end + Duration::minutes(16)).await;
    assert!(world.host.transcripts.lock().unwrap().is_empty());
    world.ms.lock().unwrap().transcripts = listed;
    world.drain(moved + Duration::minutes(16)).await;
    assert!(!world.host.transcripts.lock().unwrap().is_empty());
}

#[tokio::test]
async fn transcripts_wait_for_consent_and_keep_uncertain_speakers_unknown() {
    let world = World::new().await;
    let (id, end) = world.held_meeting().await;
    let after = end + Duration::minutes(16);
    world.drain(after).await;
    assert!(world.calls("GET", "/content").is_empty(), "no consent yet");
    assert_eq!(
        world.host.unavailable.lock().unwrap()[0].1,
        TranscriptUnavailable::ConsentMissing
    );

    world.service.set_consent("a", &id, true, "test").unwrap();
    world.drain(after).await;
    let delivered = world.host.transcripts.lock().unwrap().clone();
    let (connection, external, transcript) = &delivered[0];
    assert_eq!((connection.as_str(), external.as_str()), ("a", "req-1"));
    let roles: Vec<_> = transcript.segments.iter().map(|s| s.role).collect();
    assert_eq!(
        roles,
        [
            SpeakerRole::Interviewer,
            SpeakerRole::Candidate,
            SpeakerRole::Unknown
        ]
    );
    assert_eq!(transcript.segments[1].text, "I built the retry queue.");
    assert_eq!(transcript.segments[1].start_ms, 4_000);
    assert_eq!(transcript.issues, [TranscriptIssue::UnattributedSpeech]);
    let detail = world.service.get("a", &id).unwrap();
    assert_eq!(detail.interview.status, Status::Transcribed);
    assert_eq!(detail.participants.len(), 3);

    world.service.set_consent("a", &id, false, "test").unwrap();
    world.drain(after).await;
    let last = world.host.unavailable.lock().unwrap().last().unwrap().1;
    assert_eq!(last, TranscriptUnavailable::ConsentDeclined);
    let count = world.host.transcripts.lock().unwrap().len();
    world.drain(after + Duration::days(3)).await;
    assert_eq!(world.host.transcripts.lock().unwrap().len(), count);
}

#[tokio::test]
async fn partial_recordings_are_flagged() {
    let world = World::new().await;
    let (id, end) = world.held_meeting().await;
    let start = end - Duration::minutes(30);
    world.ms.lock().unwrap().transcripts = vec![json!({
        "id": "t1",
        "createdDateTime": start + Duration::minutes(10),
        "endDateTime": end - Duration::minutes(10),
    })];
    world.service.set_consent("a", &id, true, "test").unwrap();
    world.drain(end + Duration::minutes(16)).await;
    let delivered = world.host.transcripts.lock().unwrap();
    let issues = &delivered[0].2.issues;
    assert!(issues.contains(&TranscriptIssue::StartsLate));
    assert!(issues.contains(&TranscriptIssue::EndsEarly));
}

#[tokio::test]
async fn missing_transcripts_and_permissions_are_reported_not_invented() {
    let world = World::new().await;
    let (id, end) = world.held_meeting().await;
    world.ms.lock().unwrap().transcripts.clear();
    world.service.set_consent("a", &id, true, "test").unwrap();
    let mut now = end + Duration::minutes(16);
    for _ in 0..5 {
        world.drain(now).await;
        now += Duration::days(2);
    }
    assert!(world.host.transcripts.lock().unwrap().is_empty());
    assert_eq!(
        world.host.unavailable.lock().unwrap().last().unwrap().1,
        TranscriptUnavailable::NotFound
    );

    let world = World::new().await;
    let (id, end) = world.held_meeting().await;
    world.service.set_consent("a", &id, true, "test").unwrap();
    let denied = json!({"error": {"code": "Forbidden",
        "innerError": {"code": "GraphAccessToTranscriptsDisabled"}}});
    for _ in 0..2 {
        world
            .ms
            .lock()
            .unwrap()
            .fail
            .push(("/transcripts", 403, denied.clone()));
    }
    world.drain(end + Duration::minutes(16)).await;
    assert_eq!(
        world.host.unavailable.lock().unwrap()[0].1,
        TranscriptUnavailable::TranscriptsDisabled
    );
    // An operator fixes the tenant and retries the dead letter.
    let dead = world.service.dead_letters("a").unwrap();
    assert!(!dead.is_empty());
    assert!(world.service.dead_letters("b").unwrap().is_empty());
    assert!(world.service.retry_dead_letter("b", dead[0].id).is_err());
    world.service.retry_dead_letter("a", dead[0].id).unwrap();
    world.drain(end + Duration::minutes(17)).await;
    assert_eq!(world.host.transcripts.lock().unwrap().len(), 1);
}

#[tokio::test]
async fn outages_are_retried_without_losing_the_transcript() {
    let world = World::new().await;
    let (id, end) = world.held_meeting().await;
    world.service.set_consent("a", &id, true, "test").unwrap();
    *world.host.down.lock().unwrap() = true;
    let now = end + Duration::minutes(16);
    world.drain(now).await;
    assert!(world.host.transcripts.lock().unwrap().is_empty());
    *world.host.down.lock().unwrap() = false;
    world.drain(now + Duration::hours(1)).await;
    assert!(!world.host.transcripts.lock().unwrap().is_empty());
}

#[tokio::test]
async fn one_tenant_cannot_reach_another() {
    let world = World::new().await;
    assert_eq!(world.service.authenticate("key-a"), Some("a"));
    assert_eq!(world.service.authenticate("key-b"), Some("b"));
    assert_eq!(world.service.authenticate(""), None);
    let id = world
        .service
        .create_meeting("a", world.meeting())
        .await
        .unwrap()
        .interview
        .id;
    let service = &world.service;
    assert!(matches!(service.get("b", &id), Err(TeamsError::NotFound)));
    assert!(service.cancel("b", &id, "").await.is_err());
    assert!(service.delete("b", &id).await.is_err());
    assert!(service.set_consent("b", &id, true, "x").is_err());
    assert!(service.notify("b", &id, "k", "hi").is_err());
    assert_eq!(
        service.get("a", &id).unwrap().interview.consent,
        Consent::Pending
    );

    service.delete("a", &id).await.unwrap();
    assert_eq!(world.calls("POST", "/cancel").len(), 1);
    assert_eq!(*world.host.deleted.lock().unwrap(), ["a-req-1"]);
    assert!(service.get("a", &id).is_err());
}

#[tokio::test]
async fn webhooks_need_the_right_subscription_state_and_tenant() {
    let world = World::new().await;
    let id = world
        .service
        .create_meeting("a", world.meeting())
        .await
        .unwrap()
        .interview
        .id;
    world.drain(Utc::now()).await;
    world.service.maintain(Utc::now()).await;
    let created = world.calls("POST", "/subscriptions");
    assert_eq!(created.len(), 4, "two per connection");
    world.service.maintain(Utc::now()).await;
    assert_eq!(world.calls("POST", "/subscriptions").len(), 4);

    let events = created
        .iter()
        .find(|s| s["resource"] == "users/organizer-a/events")
        .unwrap();
    assert!(events["notificationUrl"]
        .as_str()
        .unwrap()
        .starts_with("https://interviews.example/channels/teams/notifications/a"));
    let state = events["clientState"].as_str().unwrap();
    // The mock numbers subscriptions by call; find the one that was accepted.
    let item = |sub: usize, state: &str, tenant: &str| {
        json!({"value": [{
            "subscriptionId": format!("sub-{sub}"), "clientState": state, "tenantId": tenant,
            "resourceData": {"id": "event-1"},
        }]})
    };
    let accepted: Vec<usize> = (0..60)
        .filter(|n| {
            let body = item(*n, state, "tenant-a");
            world.service.accept_notifications("a", &body).unwrap() == 1
        })
        .collect();
    assert_eq!(accepted.len(), 1, "a client state fits one subscription");
    let sub = accepted[0];
    for (body, connection) in [
        (item(sub, "wrong", "tenant-a"), "a"),
        (item(sub, state, "tenant-b"), "a"),
        (item(sub, state, "tenant-a"), "b"),
    ] {
        assert_eq!(
            world
                .service
                .accept_notifications(connection, &body)
                .unwrap(),
            0
        );
    }

    // A duplicate delivery is one job.
    world.ms.lock().unwrap().event["attendees"] = json!([{
        "emailAddress": {"address": "Priya@example.com"}, "status": {"response": "accepted"}}]);
    let body = item(sub, state, "tenant-a");
    world.service.accept_notifications("a", &body).unwrap();
    let before = world.calls("GET", "/events/").len();
    world.drain(Utc::now()).await;
    assert_eq!(world.calls("GET", "/events/").len(), before + 1);
    let detail = world.service.get("a", &id).unwrap();
    assert_eq!(
        detail.interview.candidate_response.as_deref(),
        Some("accepted")
    );
}

struct Signer {
    pair: KeyPair,
}

impl Signer {
    /// Publishes a fresh key as the Bot Framework signing key.
    fn install(world: &World) -> Self {
        let pair = KeyPair::generate(KeySize::Rsa2048).unwrap();
        let public: PublicKeyComponents<Vec<u8>> = pair.public_key().into();
        world.ms.lock().unwrap().jwks = json!({"keys": [{
            "kty": "RSA", "use": "sig", "kid": "k1",
            "n": URL_SAFE_NO_PAD.encode(public.n), "e": URL_SAFE_NO_PAD.encode(public.e),
            "endorsements": ["msteams"],
        }]});
        Self { pair }
    }

    fn sign(&self, change: Value, service_url: &str) -> String {
        let now = Utc::now().timestamp();
        let mut claims = json!({"iss": "https://api.botframework.com", "aud": "bot-app",
            "nbf": now - 10, "exp": now + 600, "serviceurl": service_url});
        for (name, value) in change.as_object().unwrap() {
            claims[name] = value.clone();
        }
        let encode = |part: Value| URL_SAFE_NO_PAD.encode(part.to_string());
        let header = json!({"alg": "RS256", "typ": "JWT", "kid": "k1"});
        let input = format!("{}.{}", encode(header), encode(claims));
        let mut signature = vec![0; self.pair.public_modulus_len()];
        self.pair
            .sign(
                &RSA_PKCS1_SHA256,
                &SystemRandom::new(),
                input.as_bytes(),
                &mut signature,
            )
            .unwrap();
        format!("Bearer {input}.{}", URL_SAFE_NO_PAD.encode(signature))
    }
}

fn activity(id: &str, text: &str, service_url: &str) -> Value {
    json!({"type": "message", "id": id, "channelId": "msteams", "serviceUrl": service_url,
        "from": {"id": "29:x", "aadObjectId": "user-1"}, "text": text,
        "conversation": {"id": "chat-1", "conversationType": "personal", "tenantId": "tenant-a"}})
}

#[tokio::test]
async fn forged_bot_requests_are_refused() {
    let world = World::new().await;
    let signer = Signer::install(&world);
    let url = world.ms.lock().unwrap().base.clone();
    let good = activity("1", "hi", &url);
    let past = Utc::now().timestamp() - 1_000;
    for token in [
        None,
        Some("Bearer nonsense".to_string()),
        Some(signer.sign(json!({"aud": "another-bot"}), &url)),
        Some(signer.sign(json!({"iss": "https://evil.example"}), &url)),
        Some(signer.sign(json!({"exp": past}), &url)),
        Some(signer.sign(json!({}), "https://other.example")),
    ] {
        let result = world
            .service
            .accept_activity("a", token.as_deref(), &good)
            .await;
        assert_eq!(result, Err(BotRejection::Unauthorized));
    }
    let token = signer.sign(json!({}), &url);
    let mut foreign = good.clone();
    foreign["conversation"]["tenantId"] = json!("tenant-b");
    let result = world
        .service
        .accept_activity("a", Some(&token), &foreign)
        .await;
    assert_eq!(result, Err(BotRejection::Unauthorized));
    // Connection b has no bot.
    assert!(world
        .service
        .accept_activity("b", Some(&token), &good)
        .await
        .is_err());
    assert!(world
        .service
        .accept_activity("a", Some(&token), &good)
        .await
        .is_ok());
}

#[tokio::test]
async fn chat_interview_needs_code_and_consent_and_ignores_duplicates() {
    let world = World::new().await;
    let signer = Signer::install(&world);
    let url = world.ms.lock().unwrap().base.clone();
    let request: ChatRequest = serde_json::from_value(json!({
        "external_id": "chat-req", "candidate": {"email": "priya@example.com"}}))
    .unwrap();
    let created = world.service.create_chat("a", request).await.unwrap();
    let code = created.link_code.unwrap();
    let token = signer.sign(json!({}), &url);
    let say = |id: &'static str, text: String| {
        let (world, token, url) = (&world, token.clone(), url.clone());
        async move {
            world
                .service
                .accept_activity("a", Some(&token), &activity(id, &text, &url))
                .await
                .unwrap();
            world.drain(Utc::now()).await;
            let sent = world.calls("POST", "/v3/conversations/");
            sent.last().unwrap()["text"].as_str().unwrap().to_string()
        }
    };
    assert!(say("1", "hello".into()).await.contains("interview code"));
    assert!(say("2", code).await.contains("consent yes"));
    assert!(say("3", "I led payments".into())
        .await
        .contains("consent yes"));
    assert!(
        world.host.sessions.lock().unwrap().is_empty(),
        "nothing before consent"
    );
    assert_eq!(say("4", "Consent YES.".into()).await, "First question?");
    assert_eq!(say("5", "I led payments".into()).await, "Next question?");
    let sent = world.calls("POST", "/v3/conversations/").len();
    say("5", "I led payments".into()).await;
    assert_eq!(world.calls("POST", "/v3/conversations/").len(), sent);
    assert_eq!(world.host.messages.lock().unwrap().len(), 1);

    let reply = say("6", "consent no".into()).await;
    assert!(reply.contains("Nothing you say"));
    assert_eq!(*world.host.deleted.lock().unwrap(), ["a-chat-req"]);
    assert_eq!(say("7", "consent yes".into()).await, "First question?");
    say("8", "the end".into()).await;
    assert!(say("9", "more".into()).await.contains("closed"));
}

fn token_with(roles: &[&str]) -> Option<String> {
    let claims = URL_SAFE_NO_PAD.encode(json!({"roles": roles}).to_string());
    Some(format!("e30.{claims}.sig"))
}

async fn check(world: &World, options: check::Options) -> Vec<Check> {
    let mut config = world.config.clone();
    config.public_base_url = None;
    check::run(&config, "b", &options, std::time::Duration::ZERO)
        .await
        .unwrap()
}

fn failures(checks: &[Check]) -> Vec<(&str, &str)> {
    checks
        .iter()
        .filter_map(|check| match &check.outcome {
            Outcome::Failed(why) => Some((check.name, why.as_str())),
            _ => None,
        })
        .collect()
}

#[tokio::test]
async fn the_connection_check_changes_nothing_unless_asked() {
    let world = World::new().await;
    world.ms.lock().unwrap().token = token_with(&["OnlineMeetings.Read.All"]);
    let checks = check(&world, check::Options::default()).await;
    let failed = failures(&checks);
    assert_eq!(failed.len(), 1, "{checks:?}");
    assert!(failed[0].1.contains("OnlineMeetingTranscript.Read.All"));
    let calls = world.ms.lock().unwrap().calls.clone();
    assert!(calls
        .iter()
        .all(|(method, path, _)| method == "GET" || path.contains("/token")));
}

#[tokio::test]
async fn the_connection_check_removes_its_meeting_even_after_a_failure() {
    let world = World::new().await;
    {
        let mut ms = world.ms.lock().unwrap();
        ms.token = token_with(&[
            "OnlineMeetings.Read.All",
            "OnlineMeetingTranscript.Read.All",
            "OnlineMeetingArtifact.Read.All",
        ]);
        ms.fail.push((
            "onlineMeetings?$filter",
            403,
            json!({"error": {"message": "No application access policy found for this app"}}),
        ));
    }
    let write = check::Options {
        write: true,
        invite: None,
    };
    let checks = check(&world, write.clone()).await;
    let failed = failures(&checks);
    assert_eq!(failed.len(), 1, "{checks:?}");
    assert!(failed[0].1.contains("30 minutes"));
    assert_eq!(world.calls("DELETE", "/events/event-1").len(), 1);

    world.ms.lock().unwrap().event = Value::Null;
    let checks = check(&world, write).await;
    assert!(failures(&checks).is_empty(), "{checks:?}");
}
