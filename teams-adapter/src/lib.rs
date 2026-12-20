//! Microsoft Teams channel adapter, built on Microsoft Graph and Bot Framework.
//!
//! It schedules meetings, invites and reminds candidates, carries bot chat, and
//! turns Teams transcripts into provider-neutral ones. It owns no interview
//! state: sessions, evidence and reports stay behind [`host::InterviewHost`].

pub mod attribution;
pub mod bot;
pub mod check;
pub mod config;
pub mod graph;
pub mod host;
mod jobs;
pub mod service;
pub mod store;
pub mod vtt;

use interview_domain::media::UnsupportedMeetingMedia;

/// Why this adapter cannot attend a meeting.
pub const LIVE_MEDIA: UnsupportedMeetingMedia = UnsupportedMeetingMedia {
    provider: "teams",
    reason: "app-hosted media needs Microsoft's .NET media library on Windows Server in Azure",
};
