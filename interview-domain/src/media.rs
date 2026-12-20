//! Contract for a future live meeting participant.
//!
//! No provider implements it today. Teams is blocked on Microsoft's .NET media
//! library (docs/RUSTY_TEAMS_AUDIT.md); `UnsupportedMeetingMedia` says so instead
//! of pretending to join.

use std::future::Future;
use std::pin::Pin;

use thiserror::Error;

pub type MediaFuture<'a, T> = Pin<Box<dyn Future<Output = Result<T, MediaError>> + Send + 'a>>;

/// Mono PCM16LE. Transports resample and decode at their own edge.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AudioFrame {
    pub sample_rate_hz: u32,
    pub offset_ms: u64,
    /// Set only when the provider identifies the speaker.
    pub participant_id: Option<String>,
    pub pcm16le: Vec<u8>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MeetingJoinRequest {
    pub join_url: String,
    pub display_name: String,
    /// Transports must refuse to capture audio when this is false.
    pub capture_consented: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum MeetingMediaEvent {
    WaitingInLobby,
    Joined,
    ParticipantJoined { participant_id: String },
    ParticipantLeft { participant_id: String },
    Audio(AudioFrame),
    Reconnecting,
    Ended { reason: String },
}

#[derive(Debug, Clone, PartialEq, Eq, Error)]
pub enum MediaError {
    #[error("{provider} live participation is not supported: {reason}")]
    Unsupported {
        provider: &'static str,
        reason: &'static str,
    },
    #[error("audio capture requires consent")]
    ConsentRequired,
    #[error("meeting media failed: {0}")]
    Transport(String),
}

pub trait MeetingMediaTransport: Send + Sync {
    fn join(&self, request: MeetingJoinRequest) -> MediaFuture<'_, Box<dyn MeetingMediaSession>>;
}

pub trait MeetingMediaSession: Send {
    /// `None` once the meeting has ended.
    fn next_event(&mut self) -> MediaFuture<'_, Option<MeetingMediaEvent>>;
    fn play(&mut self, frame: AudioFrame) -> MediaFuture<'_, ()>;
    /// Drops queued playback when the candidate interrupts.
    fn stop_playback(&mut self) -> MediaFuture<'_, ()>;
    fn leave(&mut self) -> MediaFuture<'_, ()>;
}

#[derive(Debug, Clone, Copy)]
pub struct UnsupportedMeetingMedia {
    pub provider: &'static str,
    pub reason: &'static str,
}

impl MeetingMediaTransport for UnsupportedMeetingMedia {
    fn join(&self, _request: MeetingJoinRequest) -> MediaFuture<'_, Box<dyn MeetingMediaSession>> {
        let error = MediaError::Unsupported {
            provider: self.provider,
            reason: self.reason,
        };
        Box::pin(async move { Err(error) })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::task::{Context, Poll, Waker};

    #[test]
    fn unsupported_transport_refuses_to_join() {
        let transport = UnsupportedMeetingMedia {
            provider: "teams",
            reason: "blocked",
        };
        let mut join = transport.join(MeetingJoinRequest {
            join_url: "https://example.test".into(),
            display_name: "Interviewer".into(),
            capture_consented: true,
        });
        let mut context = Context::from_waker(Waker::noop());
        match join.as_mut().poll(&mut context) {
            Poll::Ready(Err(MediaError::Unsupported { provider, .. })) => {
                assert_eq!(provider, "teams")
            }
            _ => panic!("join must be refused"),
        }
    }
}
