//! Provider-neutral transcript of a meeting that people held themselves.
//!
//! Adapters normalize provider formats into these types. Text is copied, never
//! rewritten, and anything the adapter could not establish is stated as an issue
//! or an `Unknown` role rather than guessed.

use serde::{Deserialize, Serialize};

pub const MEETING_TRANSCRIPT_SCHEMA: u16 = 1;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SpeakerRole {
    Candidate,
    Interviewer,
    /// Not established. Never scored.
    Unknown,
}

/// Why a segment got its role.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AttributionBasis {
    /// The speaker name matched one attendee whose signed-in email is expected.
    AttendanceEmail,
    /// The speaker name matched an expected name. Names are self-chosen.
    DisplayName,
    /// The name fits more than one person.
    AmbiguousName,
    NoMatch,
    NoSpeakerLabel,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AttributionConfidence {
    High,
    Medium,
    None,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct MeetingSegment {
    pub index: u32,
    /// Offsets from the start of the transcript.
    pub start_ms: u64,
    pub end_ms: u64,
    pub speaker_label: Option<String>,
    pub role: SpeakerRole,
    pub basis: AttributionBasis,
    pub confidence: AttributionConfidence,
    pub text: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TranscriptIssue {
    /// Nothing was captured between the meeting start, or the previous
    /// transcript, and this one.
    StartsLate,
    EndsEarly,
    /// No attendance report, so missing parts cannot be ruled out.
    CoverageUnverified,
    MalformedCues,
    UnattributedSpeech,
    RosterUnavailable,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct MeetingTranscript {
    pub schema_version: u16,
    pub provider: String,
    pub transcript_id: String,
    pub started_at_ms: Option<u64>,
    pub segments: Vec<MeetingSegment>,
    pub issues: Vec<TranscriptIssue>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TranscriptUnavailable {
    PermissionDenied,
    TranscriptsDisabled,
    SpeakerAttributionDisabled,
    NotFound,
    Empty,
    ConsentMissing,
    ConsentDeclined,
    MeetingCancelled,
    ProcessingFailed,
}
