//! Background work: the job handlers, subscriptions and retention.

use std::sync::Arc;
use std::time::Duration as StdDuration;

use chrono::{DateTime, Duration, TimeZone, Utc};
use interview_domain::meeting::{
    MeetingSegment, MeetingTranscript, SpeakerRole, TranscriptIssue, TranscriptUnavailable,
    MEETING_TRANSCRIPT_SCHEMA,
};
use serde_json::json;

use crate::attribution::Attributor;
use crate::bot::BotMessage;
use crate::graph::{Attendance, GraphError, TranscriptInfo};
use crate::host::HostError;
use crate::service::{TeamsError, TeamsService};
use crate::store::{Consent, Conversation, Interview, Job, Kind, Participation, Status};
use crate::vtt;

const WORKERS: usize = 4;
const IDLE: StdDuration = StdDuration::from_secs(2);
/// Waits after the first check, for a transcript or attendance report that
/// Microsoft has not published yet.
const TRANSCRIPT_WAITS: [Duration; 3] =
    [Duration::hours(1), Duration::hours(4), Duration::hours(24)];
/// Attendance and transcript clocks may differ by this much.
const COVERAGE_SLACK: Duration = Duration::minutes(2);
const SUBSCRIPTION_LIFE: Duration = Duration::hours(48);
const RENEW_BEFORE: Duration = Duration::hours(12);

const ASK_CODE: &str = "Please send the interview code you received.";
const ASK_CONSENT: &str = "Your chat is linked to your interview. An AI system will use what you \
say in the interview to prepare an assessment that a person reviews. Reply \"consent yes\" to \
agree or \"consent no\" to decline.";
const DECLINED: &str =
    "Understood. Nothing you say will be assessed. Contact the organizer if you have questions.";
const NOT_HERE: &str = "Your interview takes place in the Teams meeting, so messages here are not \
part of it. You can send \"consent yes\" or \"consent no\" at any time.";
const CLOSED: &str = "This interview is closed. Thank you.";

enum Outcome {
    Done,
    Later(DateTime<Utc>, &'static str),
}

enum Failure {
    Retry(String),
    /// Retrying cannot help until someone fixes the cause.
    Permanent(String),
}

impl From<TeamsError> for Failure {
    fn from(error: TeamsError) -> Self {
        match error {
            TeamsError::Graph(error) => error.into(),
            TeamsError::Host(error) => error.into(),
            TeamsError::Store(_) => Self::Retry(error.to_string()),
            _ => Self::Permanent(error.to_string()),
        }
    }
}

impl From<GraphError> for Failure {
    fn from(error: GraphError) -> Self {
        if error.is_transient() {
            Self::Retry(error.to_string())
        } else {
            Self::Permanent(error.to_string())
        }
    }
}

impl From<HostError> for Failure {
    fn from(error: HostError) -> Self {
        match error {
            HostError::Unavailable => Self::Retry(error.to_string()),
            HostError::Refused(_) => Self::Permanent(error.to_string()),
        }
    }
}

impl From<rusqlite::Error> for Failure {
    fn from(error: rusqlite::Error) -> Self {
        TeamsError::from(error).into()
    }
}

fn unavailable_reason(error: &GraphError) -> TranscriptUnavailable {
    if error.has_code("GraphAccessToTranscriptsDisabled") {
        TranscriptUnavailable::TranscriptsDisabled
    } else if error.has_code("SpeakerAttributionNotAllowed") {
        TranscriptUnavailable::SpeakerAttributionDisabled
    } else {
        match error {
            GraphError::Denied { .. } | GraphError::Auth(_) => {
                TranscriptUnavailable::PermissionDenied
            }
            GraphError::NotFound => TranscriptUnavailable::NotFound,
            _ => TranscriptUnavailable::ProcessingFailed,
        }
    }
}

/// Copies every cue. Uncertain speakers are labelled, not resolved.
pub(crate) fn build_transcript(
    info: &TranscriptInfo,
    parsed: vtt::ParsedVtt,
    interview: &Interview,
    roster: Option<&Attendance>,
    captured_until: Option<DateTime<Utc>>,
    last: bool,
) -> MeetingTranscript {
    let records = roster.map(|roster| roster.records.as_slice());
    let attributor = Attributor {
        candidate: &interview.candidate,
        interviewers: &interview.interviewers,
        roster: records.unwrap_or_default(),
    };
    let segments: Vec<MeetingSegment> = parsed
        .cues
        .into_iter()
        .zip(0..)
        .map(|(cue, index)| {
            let found = attributor.attribute(cue.speaker.as_deref());
            MeetingSegment {
                index,
                start_ms: cue.start_ms,
                end_ms: cue.end_ms,
                speaker_label: cue.speaker,
                role: found.role,
                basis: found.basis,
                confidence: found.confidence,
                text: cue.text,
            }
        })
        .collect();
    let mut issues = Vec::new();
    if roster.is_none() {
        issues.push(TranscriptIssue::RosterUnavailable);
    }
    let ended = roster.and_then(|roster| roster.ended);
    match (captured_until, info.created, info.ended, ended) {
        (Some(until), Some(created), Some(stopped), Some(meeting_ended)) => {
            if created > until + COVERAGE_SLACK {
                issues.push(TranscriptIssue::StartsLate);
            }
            if last && stopped + COVERAGE_SLACK < meeting_ended {
                issues.push(TranscriptIssue::EndsEarly);
            }
        }
        _ => issues.push(TranscriptIssue::CoverageUnverified),
    }
    if parsed.malformed > 0 {
        issues.push(TranscriptIssue::MalformedCues);
    }
    if segments.iter().any(|s| s.role == SpeakerRole::Unknown) {
        issues.push(TranscriptIssue::UnattributedSpeech);
    }
    MeetingTranscript {
        schema_version: MEETING_TRANSCRIPT_SCHEMA,
        provider: "teams".into(),
        transcript_id: info.id.clone(),
        started_at_ms: info
            .created
            .and_then(|time| time.timestamp_millis().try_into().ok()),
        segments,
        issues,
    }
}

impl TeamsService {
    /// Runs jobs, renews subscriptions and applies retention until dropped.
    pub fn spawn(self: &Arc<Self>) {
        for _ in 0..WORKERS {
            let service = self.clone();
            tokio::spawn(async move {
                loop {
                    if service.run_due(Utc::now(), 1).await == 0 {
                        tokio::time::sleep(IDLE).await;
                    }
                }
            });
        }
        let service = self.clone();
        tokio::spawn(async move {
            loop {
                service.maintain(Utc::now()).await;
                tokio::time::sleep(StdDuration::from_secs(60)).await;
            }
        });
    }

    /// Runs up to `limit` due jobs and returns how many ran.
    pub async fn run_due(&self, now: DateTime<Utc>, limit: usize) -> usize {
        let jobs = match self.store.claim(now, limit) {
            Ok(jobs) => jobs,
            Err(error) => {
                tracing::error!(%error, "cannot read the Teams job queue");
                return 0;
            }
        };
        for job in &jobs {
            let stored = match self.run(job, now).await {
                Ok(Outcome::Done) => self.store.finish(job.id),
                Ok(Outcome::Later(run_at, reason)) => self.store.poll_later(job.id, run_at, reason),
                Err(failure) => {
                    let (error, permanent) = match failure {
                        Failure::Retry(error) => (error, false),
                        Failure::Permanent(error) => (error, true),
                    };
                    self.store.fail(job, &error, permanent, now).map(|dead| {
                        tracing::warn!(job = job.id, kind = job.kind, %error, dead, "Teams job failed");
                        if dead {
                            self.host.audit(
                                &job.connection_id,
                                "teams.job.dead",
                                &job.id.to_string(),
                                "failure",
                                &job.kind,
                            );
                        }
                    })
                }
            };
            if let Err(error) = stored {
                tracing::error!(%error, job = job.id, "cannot record a Teams job result");
            }
        }
        jobs.len()
    }

    async fn run(&self, job: &Job, now: DateTime<Utc>) -> Result<Outcome, Failure> {
        if job.kind == "bot_message" {
            return self.bot_message(job).await.map(|()| Outcome::Done);
        }
        let interview = match &job.interview_id {
            Some(id) => self.store.get(&job.connection_id, id)?,
            None => None,
        };
        let Some(interview) = interview else {
            return Ok(Outcome::Done);
        };
        if job.kind == "unavailable" {
            let reason = serde_json::from_value(job.payload.clone())
                .map_err(|_| Failure::Permanent("unreadable job".into()))?;
            // Consent may have been given again while this waited.
            let withdrawn = reason == TranscriptUnavailable::ConsentDeclined;
            if withdrawn && interview.consent != Consent::Declined {
                return Ok(Outcome::Done);
            }
            if interview.kind == Kind::Chat {
                if let Some(session) = &interview.session_id {
                    match self
                        .host
                        .delete_session(&interview.connection_id, session)
                        .await
                    {
                        Ok(()) | Err(HostError::Refused(404)) => {}
                        Err(error) => return Err(error.into()),
                    }
                    self.store.clear_session(&interview.id)?;
                }
            } else {
                self.report(&interview, reason).await?;
            }
            return Ok(Outcome::Done);
        }
        if interview.status == Status::Cancelled {
            return Ok(Outcome::Done);
        }
        match job.kind.as_str() {
            "resolve_meeting" => self.online_meeting(&interview).await.map(|_| Outcome::Done),
            "sync_event" => self.sync_event(interview).await.map(|_| Outcome::Done),
            "call_event" => self.call_event(&interview, job, now),
            "notify" => self.notify_candidate(interview, job, now).await,
            "transcript" => self.transcript(interview, job, now).await,
            _ => Err(Failure::Permanent("unknown job kind".into())),
        }
    }

    async fn report(
        &self,
        interview: &Interview,
        reason: TranscriptUnavailable,
    ) -> Result<(), Failure> {
        match self
            .host
            .transcript_unavailable(&interview.connection_id, &interview.external_id, reason)
            .await
        {
            Err(HostError::Refused(404)) => Ok(()),
            other => Ok(other?),
        }
    }

    async fn online_meeting(&self, interview: &Interview) -> Result<String, Failure> {
        if let Some(id) = &interview.online_meeting_id {
            return Ok(id.clone());
        }
        let join_url = interview
            .join_url
            .as_deref()
            .ok_or_else(|| Failure::Permanent("the event has no Teams meeting".into()))?;
        let id = self
            .link(&interview.connection_id)?
            .graph
            .find_online_meeting(join_url)
            .await?;
        self.store.set_online_meeting(&interview.id, &id)?;
        Ok(id)
    }

    /// Takes over changes made in Outlook. Returns the current interview, or
    /// `None` when the meeting was cancelled or deleted there.
    async fn sync_event(&self, interview: Interview) -> Result<Option<Interview>, Failure> {
        let Some(event_id) = &interview.event_id else {
            return Ok(Some(interview));
        };
        let graph = &self.link(&interview.connection_id)?.graph;
        let event = match graph.get_event(event_id).await {
            Ok(event) if !event.cancelled => event,
            Ok(_) | Err(GraphError::NotFound) => {
                // A deleted calendar entry does not undo a meeting that ran.
                if interview.status == Status::Scheduled {
                    self.mark_cancelled(&interview)?;
                    return Ok(None);
                }
                return Ok(Some(interview));
            }
            Err(error) => return Err(error.into()),
        };
        let email = interview.candidate.email.to_lowercase();
        if let Some((_, response)) = event.responses.iter().find(|(who, _)| *who == email) {
            self.store.set_candidate_response(&interview.id, response)?;
        }
        let moved = event.start.timestamp() != interview.start.timestamp()
            || event.end.timestamp() != interview.end.timestamp();
        if moved && interview.status == Status::Scheduled {
            self.store
                .set_times(&interview.id, event.start, event.end)?;
            let updated = self.store.get(&interview.connection_id, &interview.id)?;
            if let Some(updated) = &updated {
                self.plan(updated)?;
            }
            return Ok(updated);
        }
        Ok(Some(interview))
    }

    fn call_event(
        &self,
        interview: &Interview,
        job: &Job,
        now: DateTime<Utc>,
    ) -> Result<Outcome, Failure> {
        match job.payload["event"].as_str() {
            Some("callEnded") => {
                self.store.advance(&interview.id, Status::Ended)?;
                let key = format!("transcript:{}:call:{}", interview.id, job.id);
                self.queue(
                    interview,
                    "transcript",
                    key,
                    json!(null),
                    now + crate::service::FIRST_TRANSCRIPT_CHECK,
                )?;
            }
            _ if interview.status == Status::Scheduled => {
                self.store.advance(&interview.id, Status::InProgress)?;
            }
            _ => {}
        }
        Ok(Outcome::Done)
    }

    async fn notify_candidate(
        &self,
        interview: Interview,
        job: &Job,
        now: DateTime<Utc>,
    ) -> Result<Outcome, Failure> {
        let reminder = job.payload["start"].as_i64();
        let interview = match reminder {
            None => interview,
            Some(start) => {
                // Outlook may have moved or cancelled the meeting since.
                let Some(interview) = self.sync_event(interview).await? else {
                    return Ok(Outcome::Done);
                };
                if interview.start.timestamp_millis() != start
                    || interview.start <= now
                    || interview.status != Status::Scheduled
                {
                    return Ok(Outcome::Done);
                }
                interview
            }
        };
        let text = match job.payload["text"].as_str() {
            Some(text) => text.to_string(),
            None => format!(
                "Reminder: your interview starts on {} UTC.{}",
                interview.start.format("%Y-%m-%d at %H:%M"),
                interview
                    .join_url
                    .as_deref()
                    .map(|url| format!("\n\nJoin: {url}"))
                    .unwrap_or_default()
            ),
        };
        let link = self.link(&interview.connection_id)?;
        if job.payload["via"] == "chat" {
            let conversation = self
                .store
                .conversation_for(&interview.connection_id, &interview.id)?;
            if let (Some(bot), Some(to)) = (&link.bot, conversation) {
                bot.send(&to.service_url, &to.conversation_id, None, &text)
                    .await?;
            }
        } else {
            link.graph
                .send_mail(&interview.candidate.email, &interview.subject, &text)
                .await?;
        }
        Ok(Outcome::Done)
    }

    async fn transcript(
        &self,
        interview: Interview,
        job: &Job,
        now: DateTime<Utc>,
    ) -> Result<Outcome, Failure> {
        let Some(interview) = self.sync_event(interview).await? else {
            return Ok(Outcome::Done);
        };
        let check_at = interview.end + crate::service::FIRST_TRANSCRIPT_CHECK;
        if interview.consent != Consent::Granted {
            if now >= interview.end {
                self.store.advance(&interview.id, Status::Ended)?;
            }
            // Granting consent queues this job again.
            if interview.consent == Consent::Pending {
                self.report(&interview, TranscriptUnavailable::ConsentMissing)
                    .await?;
            }
            return Ok(Outcome::Done);
        }
        let result = self.fetch_transcripts(&interview).await;
        let (found, complete) = match result {
            Ok(counts) => counts,
            Err(FetchError::Graph(error)) => {
                if !error.is_transient() {
                    self.report(&interview, unavailable_reason(&error)).await?;
                }
                return Err(error.into());
            }
            Err(FetchError::Unreadable) => {
                self.report(&interview, TranscriptUnavailable::ProcessingFailed)
                    .await?;
                return Err(Failure::Permanent("unreadable transcript".into()));
            }
            Err(FetchError::Other(failure)) => return Err(failure),
        };
        if found && complete {
            return Ok(Outcome::Done);
        }
        if now < check_at {
            // Too early to conclude anything. The planned check must stay
            // queued even if the meeting was moved while it ran.
            return Ok(if job.payload["planned"] == true {
                Outcome::Later(check_at, "waiting for the meeting to end")
            } else {
                Outcome::Done
            });
        }
        if let Some(wait) = TRANSCRIPT_WAITS.get(job.polls as usize) {
            return Ok(Outcome::Later(now + *wait, "waiting for Microsoft Teams"));
        }
        if !found {
            self.report(&interview, TranscriptUnavailable::NotFound)
                .await?;
        }
        Ok(Outcome::Done)
    }

    /// Returns whether any transcript was delivered, and whether the attendance
    /// report was there to check speakers and coverage.
    async fn fetch_transcripts(&self, interview: &Interview) -> Result<(bool, bool), FetchError> {
        let graph = &self
            .link(&interview.connection_id)
            .map_err(Failure::from)?
            .graph;
        let meeting = match &interview.online_meeting_id {
            Some(id) => id.clone(),
            None => {
                let join_url = interview.join_url.as_deref().ok_or(GraphError::NotFound)?;
                let id = graph.find_online_meeting(join_url).await?;
                self.store
                    .set_online_meeting(&interview.id, &id)
                    .map_err(Failure::from)?;
                id
            }
        };
        let mut transcripts = graph.transcripts(&meeting).await?;
        transcripts.sort_by_key(|info| info.created);
        let (roster, roster_final) = match graph.attendance(&meeting).await {
            Ok(roster) if !roster.records.is_empty() => (Some(roster), true),
            Ok(_) => (None, false),
            Err(error) if error.is_transient() => return Err(error.into()),
            // Waiting does not grant a permission.
            Err(_) => (None, true),
        };
        if let Some(roster) = &roster {
            let rows: Vec<Participation> = roster
                .records
                .iter()
                .flat_map(|record| {
                    record.intervals.iter().map(|(joined, left)| Participation {
                        name: record.name.clone(),
                        role: record.role.clone(),
                        joined: *joined,
                        left: *left,
                    })
                })
                .collect();
            self.store
                .replace_participations(&interview.id, &rows)
                .map_err(Failure::from)?;
            self.store
                .advance(&interview.id, Status::Ended)
                .map_err(Failure::from)?;
        }
        let mut captured_until = roster.as_ref().and_then(|roster| roster.started);
        let mut delivered = false;
        let mut empty = false;
        for (index, info) in transcripts.iter().enumerate() {
            let content = graph.transcript_vtt(&meeting, &info.id).await?;
            let parsed = vtt::parse(&content).ok_or(FetchError::Unreadable)?;
            if parsed.cues.is_empty() {
                if parsed.malformed > 0 {
                    return Err(FetchError::Unreadable);
                }
                empty = true;
                continue;
            }
            let last = index + 1 == transcripts.len();
            let transcript = build_transcript(
                info,
                parsed,
                interview,
                roster.as_ref(),
                captured_until,
                last,
            );
            captured_until = info.ended.or(captured_until);
            // Consent may have been withdrawn while we were downloading.
            let current = self
                .store
                .get(&interview.connection_id, &interview.id)
                .map_err(Failure::from)?;
            if !current.is_some_and(|now| {
                now.consent == Consent::Granted && now.status != Status::Cancelled
            }) {
                return Ok((true, true));
            }
            self.host
                .deliver_transcript(
                    &interview.connection_id,
                    &interview.external_id,
                    &transcript,
                )
                .await
                .map_err(Failure::from)?;
            delivered = true;
        }
        if delivered {
            self.store
                .set_status(&interview.id, Status::Transcribed)
                .map_err(Failure::from)?;
            self.host.audit(
                &interview.connection_id,
                "teams.transcript.deliver",
                &interview.id,
                "success",
                "",
            );
        } else if empty && roster_final {
            self.report(interview, TranscriptUnavailable::Empty).await?;
            return Ok((true, true));
        }
        Ok((delivered, roster_final))
    }

    async fn bot_message(&self, job: &Job) -> Result<(), Failure> {
        let message: BotMessage = serde_json::from_value(job.payload.clone())
            .map_err(|_| Failure::Permanent("unreadable job".into()))?;
        let connection = job.connection_id.as_str();
        let bot = self
            .link(connection)?
            .bot
            .as_ref()
            .ok_or_else(|| Failure::Permanent("the bot is not configured".into()))?;
        let (reply, finished) = self.answer(connection, &message).await?;
        if !reply.is_empty() {
            bot.send(
                &message.service_url,
                &message.conversation_id,
                Some(&message.activity_id),
                &reply,
            )
            .await?;
        }
        if let Some(id) = finished {
            self.store.set_status(&id, Status::Completed)?;
        }
        Ok(())
    }

    /// The reply, plus the interview to close once the reply is sent. Every path
    /// gives the same answer again if sending fails and the job repeats.
    async fn answer(
        &self,
        connection: &str,
        message: &BotMessage,
    ) -> Result<(String, Option<String>), Failure> {
        let say = |text: &str| Ok((text.to_string(), None));
        let text = message.text.trim();
        let current = match self
            .store
            .conversation(connection, &message.conversation_id)?
        {
            Some(conversation) if conversation.user_id != message.user_id => return say(""),
            Some(conversation) => self.store.get(connection, &conversation.interview_id)?,
            None => None,
        };
        if text.len() == 32 && text.chars().all(|c| c.is_ascii_hexdigit()) {
            if let Some(wanted) = self
                .store
                .by_link_code(connection, &text.to_ascii_lowercase())?
                .filter(Interview::is_open)
            {
                if current.as_ref().is_some_and(|item| item.id == wanted.id) {
                    return say(ASK_CONSENT);
                }
                if current.as_ref().is_some_and(Interview::is_open) {
                    return say("This chat already has an open interview. Finish it first.");
                }
                self.store.unbind(connection, &message.conversation_id)?;
                let bound = self.store.bind(
                    connection,
                    &Conversation {
                        interview_id: wanted.id.clone(),
                        conversation_id: message.conversation_id.clone(),
                        service_url: message.service_url.clone(),
                        user_id: message.user_id.clone(),
                    },
                )?;
                if !bound {
                    return say(ASK_CODE);
                }
                self.host
                    .audit(connection, "teams.chat.link", &wanted.id, "success", "");
                return say(ASK_CONSENT);
            }
        }
        let Some(interview) = current else {
            return say(ASK_CODE);
        };
        if interview.status == Status::Cancelled {
            return say(CLOSED);
        }
        let words = text
            .trim_end_matches('.')
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ")
            .to_lowercase();
        if words == "consent yes" || words == "consent no" {
            let granted = words == "consent yes";
            self.set_consent(connection, &interview.id, granted, "candidate chat")?;
            if !granted {
                return say(DECLINED);
            }
            if interview.kind == Kind::Meeting {
                return say("Thank you. Your consent is recorded.");
            }
            if interview.status == Status::Completed {
                return say(CLOSED);
            }
            return Ok((self.start_session(&interview).await?, None));
        }
        if interview.kind == Kind::Meeting {
            return say(NOT_HERE);
        }
        match interview.consent {
            Consent::Pending => return say(ASK_CONSENT),
            Consent::Declined => return say(DECLINED),
            Consent::Granted => {}
        }
        if interview.status == Status::Completed {
            return say(CLOSED);
        }
        if text.chars().count() > 20_000 {
            return say("That message is too long. Please send a shorter answer.");
        }
        if interview.session_id.is_none() {
            // Consent was recorded for the candidate; nothing was asked yet.
            return Ok((self.start_session(&interview).await?, None));
        }
        let event = format!("{}:{}", message.conversation_id, message.activity_id);
        match self
            .host
            .message(connection, &interview.external_id, &event, text)
            .await
        {
            Ok(reply) => Ok((reply.text, reply.complete.then_some(interview.id))),
            Err(HostError::Refused(409)) => Ok((CLOSED.to_string(), Some(interview.id))),
            Err(error) => Err(error.into()),
        }
    }

    /// Renews webhook subscriptions and applies retention.
    pub async fn maintain(&self, now: DateTime<Utc>) {
        if let Some(days) = self.retention_days {
            match self.store.purge_before(now - Duration::days(days)) {
                Ok(0) => {}
                Ok(deleted) => tracing::info!(deleted, "purged expired Teams interviews"),
                Err(error) => tracing::error!(%error, "cannot purge Teams interviews"),
            }
        }
        let Some(base) = &self.public_base_url else {
            return;
        };
        for connection in self.links.keys() {
            if let Err(error) = self.maintain_connection(connection, base, now).await {
                tracing::error!(%error, connection, "cannot maintain Graph subscriptions");
            }
        }
    }

    async fn maintain_connection(
        &self,
        connection: &str,
        base: &str,
        now: DateTime<Utc>,
    ) -> Result<(), TeamsError> {
        let graph = &self.link(connection)?.graph;
        let mut wanted = vec![
            (
                "events".to_string(),
                graph.events_resource(),
                "updated,deleted",
            ),
            (
                "transcripts".to_string(),
                graph.transcripts_resource(),
                "created",
            ),
        ];
        for item in self.store.open_interviews(connection)? {
            let near = item.start - Duration::hours(24) <= now && now <= item.end + COVERAGE_SLACK;
            if let (true, Some(url)) = (near, &item.join_url) {
                let url = urlencoding::encode(url);
                wanted.push((
                    format!("call:{}", item.id),
                    format!("communications/onlineMeetings(joinWebUrl='{url}')/meetingCallEvents"),
                    "updated",
                ));
            }
        }
        for old in self.store.subscriptions(connection)? {
            if !wanted.iter().any(|(kind, ..)| *kind == old.kind) {
                if let Some(id) = &old.graph_id {
                    // It expires on its own if this fails.
                    let _ = graph.unsubscribe(id).await;
                }
                self.store.drop_subscription(connection, &old.kind)?;
            }
        }
        let url = format!("{base}/channels/teams/notifications/{connection}");
        for (kind, resource, change) in wanted {
            let mut item = self.store.subscription(connection, &kind)?;
            let fresh =
                item.graph_id.is_some() && item.expires.is_some_and(|at| at > now + RENEW_BEFORE);
            if fresh || item.next_attempt > now {
                continue;
            }
            let expires = now + SUBSCRIPTION_LIFE;
            let renewed = match &item.graph_id {
                Some(id) => match graph.renew_subscription(id, expires).await {
                    Ok(()) => Some(Ok((id.clone(), expires))),
                    Err(GraphError::NotFound) => None,
                    Err(error) => Some(Err(error)),
                },
                None => None,
            };
            let result = match renewed {
                Some(result) => result,
                None => {
                    graph
                        .subscribe(&resource, change, &url, &item.client_state, expires)
                        .await
                }
            };
            match result {
                Ok((id, expires)) => {
                    item.graph_id = Some(id);
                    item.expires = Some(expires);
                    item.last_error = None;
                    item.next_attempt = Utc.timestamp_nanos(0);
                }
                Err(error) => {
                    tracing::warn!(%error, connection, kind, "Graph subscription failed");
                    item.last_error = Some(error.to_string());
                    item.next_attempt = now + Duration::minutes(15);
                }
            }
            self.store.save_subscription(&item)?;
        }
        Ok(())
    }
}

enum FetchError {
    Graph(GraphError),
    Unreadable,
    Other(Failure),
}

impl From<GraphError> for FetchError {
    fn from(error: GraphError) -> Self {
        Self::Graph(error)
    }
}

impl From<Failure> for FetchError {
    fn from(failure: Failure) -> Self {
        Self::Other(failure)
    }
}
