//! Scheduling, consent and inbound webhooks. Slow or repeatable work becomes a
//! job; see `jobs.rs`.

use std::collections::HashMap;
use std::sync::Arc;
use std::time::Duration as StdDuration;

use chrono::{DateTime, Duration, Utc};
use interview_domain::meeting::TranscriptUnavailable;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use thiserror::Error;
use uuid::Uuid;

use crate::attribution::Person;
use crate::bot::{BotClient, BotRejection};
use crate::config::{ConnectionConfig, TeamsConfig};
use crate::graph::{GraphClient, GraphError, NewEvent, TokenSource};
use crate::host::{HostError, InterviewHost, SessionRequest};
use crate::store::{Consent, Interview, Job, Kind, NewJob, Participation, Status, TeamsStore};

const GRAPH_SCOPE: &str = "https://graph.microsoft.com/.default";
const BOT_SCOPE: &str = "https://api.botframework.com/.default";
/// Teams needs time to publish a transcript after the meeting.
pub(crate) const FIRST_TRANSCRIPT_CHECK: Duration = Duration::minutes(15);

const NOTICE: &str = "This interview may be transcribed by Microsoft Teams. With your consent, \
the transcript is used to prepare an assessment that a person reviews. You can decline or \
withdraw consent at any time by telling the organizer.";

#[derive(Debug, Error)]
pub enum TeamsError {
    #[error("unknown interview")]
    NotFound,
    #[error("{0}")]
    Invalid(String),
    #[error("{0}")]
    Conflict(String),
    #[error(transparent)]
    Graph(#[from] GraphError),
    #[error(transparent)]
    Host(#[from] HostError),
    #[error("Teams state store failed")]
    Store(#[from] rusqlite::Error),
}

type Result<T> = std::result::Result<T, TeamsError>;

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PersonInput {
    pub email: String,
    pub name: Option<String>,
}

fn default_offsets() -> Vec<i64> {
    vec![1440, 60, 10]
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct MeetingRequest {
    pub external_id: String,
    pub subject: String,
    #[serde(default)]
    pub message: String,
    pub start: DateTime<Utc>,
    pub end: DateTime<Utc>,
    pub candidate: PersonInput,
    #[serde(default)]
    pub interviewers: Vec<PersonInput>,
    #[serde(default = "default_offsets")]
    pub reminder_offsets_minutes: Vec<i64>,
    pub template_id: Option<String>,
    pub workflow_id: Option<String>,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ChatRequest {
    pub external_id: String,
    pub candidate: PersonInput,
    pub template_id: Option<String>,
    pub workflow_id: Option<String>,
}

#[derive(Debug, Serialize)]
pub struct Created {
    #[serde(flatten)]
    pub interview: Interview,
    /// Give this only to the candidate. It links their Teams chat and is not
    /// stored, so it cannot be shown again.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub link_code: Option<String>,
}

#[derive(Debug, Serialize)]
pub struct Detail {
    #[serde(flatten)]
    pub interview: Interview,
    pub participants: Vec<Participation>,
}

#[derive(Debug, Serialize)]
pub struct SubscriptionHealth {
    pub kind: String,
    pub active: bool,
    pub expires: Option<DateTime<Utc>>,
    pub last_error: Option<String>,
}

#[derive(Debug, Serialize)]
pub struct Health {
    pub connection: String,
    pub webhooks_enabled: bool,
    pub bot_enabled: bool,
    pub subscriptions: Vec<SubscriptionHealth>,
    pub jobs: HashMap<String, i64>,
    pub oldest_due: Option<DateTime<Utc>>,
}

pub(crate) struct Link {
    pub config: ConnectionConfig,
    pub graph: GraphClient,
    pub bot: Option<BotClient>,
}

pub struct TeamsService {
    pub(crate) store: TeamsStore,
    pub(crate) host: Arc<dyn InterviewHost>,
    pub(crate) links: HashMap<String, Link>,
    pub(crate) public_base_url: Option<String>,
    pub(crate) retention_days: Option<i64>,
}

fn person(input: &PersonInput) -> Result<Person> {
    let email = input.email.trim();
    let valid = email
        .split_once('@')
        .is_some_and(|(user, host)| !user.is_empty() && host.contains('.'))
        && email.len() <= 254
        && !email
            .chars()
            .any(|c| c.is_whitespace() || c.is_control() || "<>,;".contains(c));
    if !valid {
        return Err(TeamsError::Invalid("invalid email address".into()));
    }
    Ok(Person {
        name: input
            .name
            .as_deref()
            .map(str::trim)
            .filter(|name| !name.is_empty())
            .map(str::to_string),
        email: email.to_string(),
    })
}

fn check_text(name: &str, value: &str, max: usize) -> Result<()> {
    if value.trim().is_empty() || value.chars().count() > max {
        return Err(TeamsError::Invalid(format!(
            "{name} must have 1 to {max} characters"
        )));
    }
    Ok(())
}

fn check_times(start: DateTime<Utc>, end: DateTime<Utc>) -> Result<()> {
    if start <= Utc::now() {
        return Err(TeamsError::Invalid("start must be in the future".into()));
    }
    if end <= start || end - start > Duration::hours(24) {
        return Err(TeamsError::Invalid(
            "end must be after start and within 24 hours".into(),
        ));
    }
    Ok(())
}

fn digest(value: &Value) -> String {
    Sha256::digest(value.to_string().as_bytes())
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

/// The ID in `name('id')` or `name/id`.
fn resource_id(resource: &str, name: &str) -> Option<String> {
    let rest = &resource[resource.to_lowercase().find(&name.to_lowercase())? + name.len()..];
    let id = match rest.strip_prefix("('") {
        Some(quoted) => quoted.split("')").next()?,
        None => rest.strip_prefix('/')?.split('/').next()?,
    };
    (!id.is_empty()).then(|| id.to_string())
}

pub(crate) fn meeting_lane(id: &str) -> String {
    format!("meeting:{id}")
}

impl TeamsService {
    pub fn new(
        config: TeamsConfig,
        store: TeamsStore,
        host: Arc<dyn InterviewHost>,
    ) -> std::result::Result<Self, String> {
        // No redirects: a redirect could carry a token to another host.
        let http = reqwest::Client::builder()
            .timeout(StdDuration::from_secs(30))
            .redirect(reqwest::redirect::Policy::none())
            .build()
            .map_err(|error| error.to_string())?;
        let endpoints = &config.endpoints;
        let links = config
            .connections
            .into_iter()
            .map(|connection| {
                let tokens = TokenSource::new(
                    http.clone(),
                    &endpoints.login,
                    &connection.tenant_id,
                    &connection.client_id,
                    connection.client_secret.clone(),
                    GRAPH_SCOPE,
                );
                let graph = GraphClient::new(
                    http.clone(),
                    &endpoints.graph,
                    tokens,
                    &connection.organizer_user_id,
                );
                let bot = connection.bot.clone().map(|bot| {
                    let tokens = TokenSource::new(
                        http.clone(),
                        &endpoints.login,
                        &connection.tenant_id,
                        &bot.app_id,
                        bot.app_secret.clone(),
                        BOT_SCOPE,
                    );
                    BotClient::new(http.clone(), bot, tokens, &endpoints.bot_openid)
                });
                let link = Link {
                    config: connection,
                    graph,
                    bot,
                };
                (link.config.id.clone(), link)
            })
            .collect();
        Ok(Self {
            store,
            host,
            links,
            public_base_url: config.public_base_url,
            retention_days: config.retention_days,
        })
    }

    /// The connection a gateway key belongs to.
    pub fn authenticate(&self, key: &str) -> Option<&str> {
        self.links
            .values()
            .find(|link| link.config.gateway_api_key.matches(key))
            .map(|link| link.config.id.as_str())
    }

    pub(crate) fn link(&self, connection: &str) -> Result<&Link> {
        self.links.get(connection).ok_or(TeamsError::NotFound)
    }

    fn interview(&self, connection: &str, id: &str) -> Result<Interview> {
        self.store.get(connection, id)?.ok_or(TeamsError::NotFound)
    }

    fn audit(&self, interview: &Interview, action: &str, detail: &str) {
        self.host.audit(
            &interview.connection_id,
            action,
            &interview.id,
            "success",
            detail,
        );
    }

    /// Safe to repeat with the same `external_id`: a retry finishes what the
    /// first attempt left open and never books twice.
    pub async fn create_meeting(
        &self,
        connection: &str,
        request: MeetingRequest,
    ) -> Result<Created> {
        let link = self.link(connection)?;
        check_text("external_id", &request.external_id, 200)?;
        check_text("subject", &request.subject, 255)?;
        if request.message.chars().count() > 10_000 {
            return Err(TeamsError::Invalid("message is too long".into()));
        }
        let candidate = person(&request.candidate)?;
        let mut interviewers = vec![link.config.organizer.clone()];
        for input in &request.interviewers {
            let interviewer = person(input)?;
            if !interviewers
                .iter()
                .any(|known| known.email.eq_ignore_ascii_case(&interviewer.email))
            {
                interviewers.push(interviewer);
            }
        }
        if interviewers
            .iter()
            .any(|known| known.email.eq_ignore_ascii_case(&candidate.email))
        {
            return Err(TeamsError::Invalid(
                "the candidate cannot also be an interviewer".into(),
            ));
        }
        let mut offsets = request.reminder_offsets_minutes.clone();
        offsets.sort_unstable();
        offsets.dedup();
        if offsets.len() > 10 || offsets.iter().any(|offset| !(1..=20_160).contains(offset)) {
            return Err(TeamsError::Invalid(
                "use at most 10 reminder offsets, each from 1 to 20160 minutes".into(),
            ));
        }
        let existing = self
            .store
            .by_external_id(connection, &request.external_id)?;
        if existing.is_none() {
            check_times(request.start, request.end)?;
            self.store.insert(
                &Interview {
                    id: Uuid::new_v4().to_string(),
                    connection_id: connection.to_string(),
                    external_id: request.external_id.clone(),
                    kind: Kind::Meeting,
                    status: Status::Scheduling,
                    consent: Consent::Pending,
                    subject: request.subject.clone(),
                    start: request.start,
                    end: request.end,
                    candidate: candidate.clone(),
                    interviewers,
                    session_id: None,
                    event_id: None,
                    online_meeting_id: None,
                    join_url: None,
                    candidate_response: None,
                    reminder_offsets_minutes: offsets,
                    template_id: request.template_id.clone(),
                    workflow_id: request.workflow_id.clone(),
                },
                None,
            )?;
        }
        let interview = self
            .store
            .by_external_id(connection, &request.external_id)?
            .ok_or(TeamsError::NotFound)?;
        let same = interview.kind == Kind::Meeting
            && interview
                .candidate
                .email
                .eq_ignore_ascii_case(&candidate.email)
            && interview.start.timestamp_millis() == request.start.timestamp_millis()
            && interview.end.timestamp_millis() == request.end.timestamp_millis();
        if !same {
            return Err(TeamsError::Conflict(
                "external_id is already used for another interview".into(),
            ));
        }
        if interview.status != Status::Scheduling {
            return Ok(Created {
                interview,
                link_code: None,
            });
        }
        self.start_session(&interview).await?;
        let body = if request.message.trim().is_empty() {
            NOTICE.to_string()
        } else {
            format!("{}\n\n{NOTICE}", request.message.trim())
        };
        let event = link
            .graph
            .create_event(&NewEvent {
                transaction_id: &interview.id,
                subject: &interview.subject,
                body: &body,
                start: interview.start,
                end: interview.end,
                attendees: std::iter::once(&interview.candidate)
                    .chain(interview.interviewers.iter().skip(1))
                    .collect(),
            })
            .await?;
        self.store
            .set_event(&interview.id, &event.id, event.join_url.as_deref())?;
        let link_code = match link.bot {
            Some(_) => {
                let code = Uuid::new_v4().simple().to_string();
                self.store.set_link_code(&interview.id, &code)?;
                Some(code)
            }
            None => None,
        };
        self.queue(
            &interview,
            "resolve_meeting",
            format!("resolve:{}", interview.id),
            json!(null),
            Utc::now(),
        )?;
        let interview = self.interview(connection, &interview.id)?;
        self.plan(&interview)?;
        self.audit(&interview, "teams.meeting.create", "");
        Ok(Created {
            interview,
            link_code,
        })
    }

    pub(crate) async fn start_session(&self, interview: &Interview) -> Result<String> {
        let started = self
            .host
            .start(
                &interview.connection_id,
                SessionRequest {
                    external_id: &interview.external_id,
                    observed: interview.kind == Kind::Meeting,
                    candidate_name: interview.candidate.name.as_deref(),
                    template_id: interview.template_id.as_deref(),
                    workflow_id: interview.workflow_id.as_deref(),
                },
            )
            .await?;
        self.store.set_session(&interview.id, &started.session_id)?;
        Ok(started.question)
    }

    /// An interview the bot holds in a one-to-one Teams chat.
    pub async fn create_chat(&self, connection: &str, request: ChatRequest) -> Result<Created> {
        if self.link(connection)?.bot.is_none() {
            return Err(TeamsError::Conflict(
                "this connection has no Teams bot".into(),
            ));
        }
        check_text("external_id", &request.external_id, 200)?;
        let candidate = person(&request.candidate)?;
        let now = Utc::now();
        let code = Uuid::new_v4().simple().to_string();
        let inserted = self.store.insert(
            &Interview {
                id: Uuid::new_v4().to_string(),
                connection_id: connection.to_string(),
                external_id: request.external_id.clone(),
                kind: Kind::Chat,
                status: Status::Scheduled,
                consent: Consent::Pending,
                subject: "Interview chat".into(),
                start: now,
                end: now + Duration::days(30),
                candidate: candidate.clone(),
                interviewers: vec![],
                session_id: None,
                event_id: None,
                online_meeting_id: None,
                join_url: None,
                candidate_response: None,
                reminder_offsets_minutes: vec![],
                template_id: request.template_id,
                workflow_id: request.workflow_id,
            },
            Some(&code),
        )?;
        let interview = self
            .store
            .by_external_id(connection, &request.external_id)?
            .ok_or(TeamsError::NotFound)?;
        if interview.kind != Kind::Chat
            || !interview
                .candidate
                .email
                .eq_ignore_ascii_case(&candidate.email)
        {
            return Err(TeamsError::Conflict(
                "external_id is already used for another interview".into(),
            ));
        }
        let linked = self
            .store
            .conversation_for(connection, &interview.id)?
            .is_some();
        if !inserted && !linked {
            // The first code may never have reached the caller. The new one
            // replaces it.
            self.store.set_link_code(&interview.id, &code)?;
        }
        self.audit(&interview, "teams.chat.create", "");
        Ok(Created {
            interview,
            link_code: (!linked).then_some(code),
        })
    }

    pub fn get(&self, connection: &str, id: &str) -> Result<Detail> {
        let interview = self.interview(connection, id)?;
        let participants = self.store.participations(id)?;
        Ok(Detail {
            interview,
            participants,
        })
    }

    pub async fn reschedule(
        &self,
        connection: &str,
        id: &str,
        start: DateTime<Utc>,
        end: DateTime<Utc>,
    ) -> Result<Interview> {
        let interview = self.interview(connection, id)?;
        let (Status::Scheduled, Some(event)) = (interview.status, &interview.event_id) else {
            return Err(TeamsError::Conflict(
                "only a scheduled meeting can be moved".into(),
            ));
        };
        check_times(start, end)?;
        self.link(connection)?
            .graph
            .move_event(event, start, end)
            .await?;
        self.store.set_times(id, start, end)?;
        let interview = self.interview(connection, id)?;
        self.plan(&interview)?;
        self.audit(&interview, "teams.meeting.move", "");
        Ok(interview)
    }

    pub async fn cancel(&self, connection: &str, id: &str, comment: &str) -> Result<Interview> {
        let interview = self.interview(connection, id)?;
        match interview.status {
            Status::Cancelled => return Ok(interview),
            Status::Transcribed | Status::Completed => {
                return Err(TeamsError::Conflict("the interview is over".into()))
            }
            Status::Scheduling => {
                return Err(TeamsError::Conflict(
                    "scheduling did not finish; repeat the create request or delete it".into(),
                ))
            }
            Status::Scheduled | Status::InProgress | Status::Ended => {}
        }
        if comment.chars().count() > 1_000 {
            return Err(TeamsError::Invalid("comment is too long".into()));
        }
        if let Some(event) = &interview.event_id {
            match self
                .link(connection)?
                .graph
                .cancel_event(event, comment)
                .await
            {
                Ok(()) | Err(GraphError::NotFound) => {}
                Err(error) => return Err(error.into()),
            }
        }
        self.mark_cancelled(&interview)?;
        self.audit(&interview, "teams.meeting.cancel", "");
        self.interview(connection, id)
    }

    pub(crate) fn mark_cancelled(&self, interview: &Interview) -> Result<()> {
        self.store.set_status(&interview.id, Status::Cancelled)?;
        self.store.cancel_jobs(&interview.id)?;
        if interview.kind == Kind::Meeting {
            self.queue_unavailable(interview, TranscriptUnavailable::MeetingCancelled)?;
        }
        Ok(())
    }

    /// Removes the interview here and in ai-service. Teams and Outlook keep
    /// their own copies, which the tenant's administrators control.
    pub async fn delete(&self, connection: &str, id: &str) -> Result<()> {
        let interview = self.interview(connection, id)?;
        let link = self.link(connection)?;
        if let (Status::Scheduled, Some(event)) = (interview.status, &interview.event_id) {
            if interview.start > Utc::now() {
                match link.graph.cancel_event(event, "").await {
                    Ok(()) | Err(GraphError::NotFound) => {}
                    Err(error) => return Err(error.into()),
                }
            }
        }
        // Stop new work before removing the session it would write to.
        self.store.set_status(id, Status::Cancelled)?;
        self.store.cancel_jobs(id)?;
        if let Some(session) = &interview.session_id {
            match self.host.delete_session(connection, session).await {
                Ok(()) | Err(HostError::Refused(404)) => {}
                Err(error) => return Err(error.into()),
            }
        }
        let call = format!("call:{id}");
        for subscription in self.store.subscriptions(connection)? {
            if let (true, Some(graph_id)) = (subscription.kind == call, &subscription.graph_id) {
                // It expires on its own if this fails.
                let _ = link.graph.unsubscribe(graph_id).await;
            }
        }
        self.store.delete(connection, id)?;
        self.audit(&interview, "teams.interview.delete", "");
        Ok(())
    }

    /// `source` says who recorded the decision, for the audit log.
    pub fn set_consent(
        &self,
        connection: &str,
        id: &str,
        granted: bool,
        source: &str,
    ) -> Result<Interview> {
        let interview = self.interview(connection, id)?;
        let consent = if granted {
            Consent::Granted
        } else {
            Consent::Declined
        };
        if interview.consent != consent {
            self.store.set_consent(id, consent)?;
            let interview = self.interview(connection, id)?;
            if !granted {
                self.queue_unavailable(&interview, TranscriptUnavailable::ConsentDeclined)?;
            } else if interview.kind == Kind::Meeting && interview.status != Status::Cancelled {
                // A new job, because a running check may have already seen the
                // old answer.
                self.queue(
                    &interview,
                    "transcript",
                    format!("transcript:{id}:{}", Uuid::new_v4()),
                    json!({"planned": true}),
                    (interview.end + FIRST_TRANSCRIPT_CHECK).max(Utc::now()),
                )?;
            }
            self.audit(
                &interview,
                "teams.consent",
                &format!("{} via {source}", consent.as_str()),
            );
        }
        self.interview(connection, id)
    }

    /// Queues a message to the candidate: Teams chat when linked, else email.
    pub fn notify(&self, connection: &str, id: &str, key: &str, text: &str) -> Result<bool> {
        let interview = self.interview(connection, id)?;
        check_text("idempotency_key", key, 200)?;
        check_text("text", text, 5_000)?;
        if !interview.is_open() {
            return Err(TeamsError::Conflict("the interview is closed".into()));
        }
        let linked = self.store.conversation_for(connection, id)?.is_some();
        let queued = self.queue(
            &interview,
            "notify",
            format!("notify:{id}:{key}"),
            json!({"via": if linked { "chat" } else { "email" }, "text": text}),
            Utc::now(),
        )?;
        self.audit(&interview, "teams.notify", "");
        Ok(queued)
    }

    pub(crate) fn queue(
        &self,
        interview: &Interview,
        kind: &str,
        key: String,
        payload: Value,
        run_at: DateTime<Utc>,
    ) -> Result<bool> {
        // Messages to people must not wait behind transcript retries.
        let lane = if kind == "notify" {
            key.clone()
        } else {
            meeting_lane(&interview.id)
        };
        Ok(self.store.enqueue(&NewJob {
            connection_id: &interview.connection_id,
            interview_id: Some(&interview.id),
            kind,
            key,
            lane,
            payload,
            run_at,
        })?)
    }

    fn queue_unavailable(
        &self,
        interview: &Interview,
        reason: TranscriptUnavailable,
    ) -> Result<()> {
        self.queue(
            interview,
            "unavailable",
            format!("unavailable:{}:{}", interview.id, Uuid::new_v4()),
            json!(reason),
            Utc::now(),
        )?;
        Ok(())
    }

    /// Reminders and the transcript check for the current meeting time. Jobs
    /// for an earlier time notice the change and do nothing.
    pub(crate) fn plan(&self, interview: &Interview) -> Result<()> {
        let now = Utc::now();
        let start_ms = interview.start.timestamp_millis();
        for offset in &interview.reminder_offsets_minutes {
            let run_at = interview.start - Duration::minutes(*offset);
            if run_at <= now {
                continue;
            }
            for via in ["email", "chat"] {
                self.queue(
                    interview,
                    "notify",
                    format!("reminder:{}:{start_ms}:{offset}:{via}", interview.id),
                    json!({"via": via, "start": start_ms}),
                    run_at,
                )?;
            }
        }
        self.plan_transcript(interview)
    }

    pub(crate) fn plan_transcript(&self, interview: &Interview) -> Result<()> {
        let run_at = (interview.end + FIRST_TRANSCRIPT_CHECK).max(Utc::now());
        self.store.reschedule(&NewJob {
            connection_id: &interview.connection_id,
            interview_id: Some(&interview.id),
            kind: "transcript",
            key: format!("transcript:{}", interview.id),
            lane: meeting_lane(&interview.id),
            payload: json!({"planned": true}),
            run_at,
        })?;
        Ok(())
    }

    /// Checks and queues a Graph notification batch. Returns how many items were
    /// accepted. Items that fail a check are dropped without saying why.
    pub fn accept_notifications(&self, connection: &str, body: &Value) -> Result<usize> {
        let link = self.link(connection)?;
        let mut accepted = 0;
        for item in body["value"].as_array().into_iter().flatten().take(1_000) {
            let Some(id) = item["subscriptionId"].as_str() else {
                continue;
            };
            let Some(mut subscription) = self.store.subscription_by_graph_id(connection, id)?
            else {
                continue;
            };
            let state = item["clientState"].as_str().unwrap_or_default();
            let tenant = item["tenantId"]
                .as_str()
                .or_else(|| item["organizationId"].as_str());
            if !subscription.client_state.matches(state)
                || !tenant.is_some_and(|id| id.eq_ignore_ascii_case(&link.config.tenant_id))
            {
                tracing::warn!(
                    connection,
                    "dropped a Graph notification that failed checks"
                );
                continue;
            }
            accepted += 1;
            if let Some(event) = item["lifecycleEvent"].as_str() {
                match event {
                    "subscriptionRemoved" => subscription.graph_id = None,
                    "reauthorizationRequired" => subscription.expires = Some(Utc::now()),
                    _ => {
                        for interview in self.store.open_interviews(connection)? {
                            let key = format!("event:{}:{}", interview.id, digest(item));
                            self.queue(&interview, "sync_event", key, json!(null), Utc::now())?;
                        }
                        continue;
                    }
                }
                subscription.next_attempt = Utc::now();
                self.store.save_subscription(&subscription)?;
                continue;
            }
            let interview = if let Some(id) = subscription.kind.strip_prefix("call:") {
                self.store.get(connection, id)?
            } else if subscription.kind == "events" {
                match item["resourceData"]["id"].as_str() {
                    Some(id) => self.store.by_event(connection, id)?,
                    None => None,
                }
            } else {
                match resource_id(
                    item["resource"].as_str().unwrap_or_default(),
                    "onlineMeetings",
                ) {
                    Some(id) => self.store.by_online_meeting(connection, &id)?,
                    None => None,
                }
            };
            // Other meetings of the organizer are none of our business.
            let Some(interview) = interview.filter(|item| item.status != Status::Cancelled) else {
                continue;
            };
            let (kind, payload) = match subscription.kind.as_str() {
                "events" => ("sync_event", json!(null)),
                "transcripts" => ("transcript", json!(null)),
                _ => (
                    "call_event",
                    json!({"event": item["resourceData"]["eventType"]}),
                ),
            };
            let key = format!("{kind}:{}:{}", interview.id, digest(item));
            self.queue(&interview, kind, key, payload, Utc::now())?;
        }
        Ok(accepted)
    }

    /// Verifies a Bot Framework activity and queues it.
    pub async fn accept_activity(
        &self,
        connection: &str,
        authorization: Option<&str>,
        activity: &Value,
    ) -> std::result::Result<(), BotRejection> {
        let bot = self
            .links
            .get(connection)
            .and_then(|link| link.bot.as_ref())
            .ok_or(BotRejection::Unauthorized)?;
        let Some(message) = bot.verify(authorization, activity).await? else {
            return Ok(());
        };
        self.store
            .enqueue(&NewJob {
                connection_id: connection,
                interview_id: None,
                kind: "bot_message",
                key: format!("bot:{}:{}", message.conversation_id, message.activity_id),
                lane: format!("chat:{}", message.conversation_id),
                payload: json!(message),
                run_at: Utc::now(),
            })
            .map_err(|_| BotRejection::Unavailable)?;
        Ok(())
    }

    pub fn dead_letters(&self, connection: &str) -> Result<Vec<Job>> {
        Ok(self.store.dead_letters(connection)?)
    }

    pub fn retry_dead_letter(&self, connection: &str, id: i64) -> Result<()> {
        if !self.store.retry_dead(connection, id)? {
            return Err(TeamsError::NotFound);
        }
        self.host.audit(
            connection,
            "teams.dead_letter.retry",
            &id.to_string(),
            "success",
            "",
        );
        Ok(())
    }

    pub fn health(&self, connection: &str) -> Result<Health> {
        let link = self.link(connection)?;
        let now = Utc::now();
        Ok(Health {
            connection: connection.to_string(),
            webhooks_enabled: self.public_base_url.is_some(),
            bot_enabled: link.bot.is_some(),
            subscriptions: self
                .store
                .subscriptions(connection)?
                .into_iter()
                .map(|item| SubscriptionHealth {
                    active: item.graph_id.is_some() && item.expires.is_some_and(|at| at > now),
                    kind: item.kind,
                    expires: item.expires,
                    last_error: item.last_error,
                })
                .collect(),
            jobs: self.store.job_counts(connection)?.into_iter().collect(),
            oldest_due: self.store.oldest_due(connection)?,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reads_ids_from_both_resource_forms() {
        for resource in [
            "users('u')/onlineMeetings('MSo=1')/transcripts('t')",
            "users/u/onlineMeetings/MSo=1/transcripts/t",
        ] {
            assert_eq!(
                resource_id(resource, "onlineMeetings").as_deref(),
                Some("MSo=1")
            );
        }
        assert_eq!(resource_id("users/u/events/1", "onlineMeetings"), None);
    }
}
