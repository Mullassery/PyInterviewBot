//! What the adapter needs from PyInterviewBot. The gateway implements it on top
//! of ai-service, which owns sessions, transcripts, evidence and reports.

use std::future::Future;
use std::pin::Pin;

use interview_domain::meeting::{MeetingTranscript, TranscriptUnavailable};
use thiserror::Error;

pub type HostFuture<'a, T> = Pin<Box<dyn Future<Output = Result<T, HostError>> + Send + 'a>>;

#[derive(Debug, Clone, PartialEq, Eq, Error)]
pub enum HostError {
    #[error("interview service is unavailable")]
    Unavailable,
    #[error("interview service refused the request ({0})")]
    Refused(u16),
}

#[derive(Debug, Clone)]
pub struct SessionRequest<'a> {
    pub external_id: &'a str,
    /// People hold the interview and the transcript arrives later.
    pub observed: bool,
    pub candidate_name: Option<&'a str>,
    pub template_id: Option<&'a str>,
    pub workflow_id: Option<&'a str>,
}

#[derive(Debug, Clone)]
pub struct SessionStarted {
    pub session_id: String,
    /// The current question. Empty for an observed interview.
    pub question: String,
}

#[derive(Debug, Clone)]
pub struct Reply {
    pub text: String,
    pub complete: bool,
}

/// Every call names the connection, which fixes the ai-service tenant.
pub trait InterviewHost: Send + Sync {
    /// Starts the session, or returns the one this external ID already has.
    fn start<'a>(
        &'a self,
        connection: &'a str,
        request: SessionRequest<'a>,
    ) -> HostFuture<'a, SessionStarted>;

    /// Repeating an event ID returns the first reply.
    fn message<'a>(
        &'a self,
        connection: &'a str,
        external_id: &'a str,
        event_id: &'a str,
        text: &'a str,
    ) -> HostFuture<'a, Reply>;

    /// Sending a transcript again replaces the earlier copy.
    fn deliver_transcript<'a>(
        &'a self,
        connection: &'a str,
        external_id: &'a str,
        transcript: &'a MeetingTranscript,
    ) -> HostFuture<'a, ()>;

    /// `ConsentDeclined` also removes transcripts delivered earlier.
    fn transcript_unavailable<'a>(
        &'a self,
        connection: &'a str,
        external_id: &'a str,
        reason: TranscriptUnavailable,
    ) -> HostFuture<'a, ()>;

    fn delete_session<'a>(&'a self, connection: &'a str, session_id: &'a str)
        -> HostFuture<'a, ()>;

    /// `detail` never holds message text, transcripts or credentials.
    fn audit(&self, connection: &str, action: &str, target: &str, outcome: &str, detail: &str);
}
