//! HTTP client for the ai-service (ASR / LLM agent / TTS / evidence engine).
//!
//! The gateway never talks to Ollama, faster-whisper, or Piper directly —
//! it only knows this contract. That keeps the real-time transport layer
//! independent of which AI providers are behind it (spec §31/§30).

use std::time::Duration;

use bytes::Bytes;
use futures_util::Stream;
use serde::{Deserialize, Serialize};
use uuid::Uuid;

/// Upper bound on a single ai-service round trip (`start_session`,
/// `agent_turn`, `transcribe`, or `synthesize_stream`). Without this,
/// `reqwest::Client::new()` never times out, so an ai-service hang (e.g.
/// Ollama stalling) blocks the gateway's `tokio::select!` session loop
/// forever instead of erroring out into `speak_recovery()`'s fallback
/// phrase (see ws_handler.rs). 20s comfortably covers a full local LLM
/// turn (qwen2.5:7b-instruct generating a multi-sentence reply) plus ASR
/// transcription of a single candidate utterance, while still keeping a
/// hung dependency from stalling the candidate's session indefinitely --
/// generous relative to the VAD's own much shorter fixed-timing constants
/// (`SILENCE_MS_TO_END_TURN` = 700ms in vad.rs) since this bounds a whole
/// AI round trip, not a speech-detection heuristic.
const AI_SERVICE_TIMEOUT: Duration = Duration::from_secs(20);

#[derive(Debug, thiserror::Error)]
pub enum AiClientError {
    #[error("ai-service request failed: {0}")]
    Request(#[from] reqwest::Error),
    #[error("ai-service returned {status}: {body}")]
    Status {
        status: reqwest::StatusCode,
        body: String,
    },
}

#[derive(Clone)]
pub struct AiClient {
    http: reqwest::Client,
    base_url: String,
    api_key: Option<String>,
    template_id: Option<String>,
    workflow_id: Option<String>,
}

#[derive(Debug, Serialize)]
struct StartSessionRequest {
    resume_seed: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    template_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    workflow_id: Option<String>,
}

#[derive(Debug, Deserialize, Clone)]
pub struct StartSessionResponse {
    pub session_id: Uuid,
    pub question_text: String,
    #[serde(default)]
    pub session_token: Option<String>,
    /// Candidate-scoped token for ai-service `/candidate/*` routes (consent,
    /// integrity events, coding). Unlike `session_token` it is safe to hand
    /// to the browser: it cannot take turns or read reports.
    #[serde(default)]
    pub candidate_token: Option<String>,
}

#[derive(Debug, Serialize)]
struct TurnRequest {
    transcript: String,
}

#[derive(Debug, Deserialize, Clone)]
pub struct TurnResponse {
    pub ai_text: String,
    pub is_complete: bool,
}

#[derive(Debug, Deserialize)]
struct TranscribeResponse {
    transcript: String,
}

#[derive(Debug, Serialize)]
struct SynthesizeRequest {
    text: String,
}

#[derive(Debug, Deserialize, Clone)]
pub struct ChannelSessionResponse {
    pub session_id: Uuid,
    pub question_text: String,
    pub template_id: String,
    #[serde(default)]
    pub new_session: bool,
}

#[derive(Debug, Deserialize, Clone)]
pub struct ChannelMessageResponse {
    pub ai_text: String,
    pub is_complete: bool,
    #[serde(default)]
    pub duplicate: bool,
}

#[derive(Debug, Serialize)]
struct ChannelSessionRequest {
    external_id: String,
    template_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    workflow_id: Option<String>,
}

#[derive(Debug, Serialize)]
struct ChannelMessageRequest {
    external_id: String,
    event_id: String,
    text: String,
    template_id: Option<String>,
}

impl AiClient {
    pub fn new(base_url: impl Into<String>) -> Self {
        Self::with_timeout(base_url, AI_SERVICE_TIMEOUT)
    }

    pub fn with_api_key(mut self, api_key: Option<String>) -> Self {
        self.api_key = api_key;
        self
    }

    pub fn with_template(mut self, template_id: Option<String>) -> Self {
        self.template_id = template_id;
        self
    }

    pub fn with_workflow(mut self, workflow_id: Option<String>) -> Self {
        self.workflow_id = workflow_id;
        self
    }

    /// Split out from `new` so tests can use a short timeout instead of
    /// waiting out the real `AI_SERVICE_TIMEOUT` against a deliberately
    /// unresponsive server.
    pub(crate) fn with_timeout(base_url: impl Into<String>, timeout: Duration) -> Self {
        Self {
            http: reqwest::Client::builder()
                .timeout(timeout)
                .build()
                .expect("reqwest client with a fixed timeout should always build"),
            base_url: base_url.into(),
            api_key: None,
            template_id: None,
            workflow_id: None,
        }
    }

    pub(crate) fn request(&self, method: reqwest::Method, path: &str) -> reqwest::RequestBuilder {
        let builder = self
            .http
            .request(method, format!("{}{}", self.base_url, path));
        match &self.api_key {
            Some(key) => builder.header("x-api-key", key),
            None => builder,
        }
    }

    pub async fn start_session(&self) -> Result<StartSessionResponse, AiClientError> {
        let resp = self
            .request(reqwest::Method::POST, "/sessions")
            .json(&StartSessionRequest {
                resume_seed: true,
                template_id: self.template_id.clone(),
                workflow_id: self.workflow_id.clone(),
            })
            .send()
            .await?;
        Ok(Self::check_status(resp).await?.json().await?)
    }

    pub async fn start_channel_session(
        &self,
        channel: &str,
        external_id: &str,
        template_id: Option<&str>,
    ) -> Result<ChannelSessionResponse, AiClientError> {
        let resp = self
            .request(
                reqwest::Method::POST,
                &format!("/channels/{channel}/sessions"),
            )
            .json(&ChannelSessionRequest {
                external_id: external_id.to_string(),
                template_id: template_id.map(str::to_string),
                workflow_id: self.workflow_id.clone(),
            })
            .send()
            .await?;
        Ok(Self::check_status(resp).await?.json().await?)
    }

    pub async fn channel_message(
        &self,
        channel: &str,
        external_id: &str,
        event_id: &str,
        text: &str,
    ) -> Result<ChannelMessageResponse, AiClientError> {
        let resp = self
            .request(
                reqwest::Method::POST,
                &format!("/channels/{channel}/messages"),
            )
            .json(&ChannelMessageRequest {
                external_id: external_id.to_string(),
                event_id: event_id.to_string(),
                text: text.to_string(),
                template_id: None,
            })
            .send()
            .await?;
        Ok(Self::check_status(resp).await?.json().await?)
    }

    pub async fn transcribe_media(
        &self,
        data: Vec<u8>,
        suffix: &str,
    ) -> Result<String, AiClientError> {
        let resp = self
            .request(reqwest::Method::POST, "/asr/transcribe-media")
            .header("content-type", "application/octet-stream")
            .header("x-filename-suffix", suffix)
            .body(data)
            .send()
            .await?;
        let parsed: TranscribeResponse = Self::check_status(resp).await?.json().await?;
        Ok(parsed.transcript)
    }

    pub async fn health(&self) -> bool {
        self.request(reqwest::Method::GET, "/health")
            .send()
            .await
            .is_ok_and(|resp| resp.status().is_success())
    }

    pub async fn agent_turn(
        &self,
        session_id: Uuid,
        transcript: &str,
        session_token: Option<&str>,
    ) -> Result<TurnResponse, AiClientError> {
        let mut request = self
            .request(
                reqwest::Method::POST,
                &format!("/sessions/{}/turn", session_id),
            )
            .json(&TurnRequest {
                transcript: transcript.to_string(),
            });
        if let Some(token) = session_token {
            request = request.header("x-session-token", token);
        }
        let resp = request.send().await?;
        Ok(Self::check_status(resp).await?.json().await?)
    }

    /// Sends a complete buffered candidate utterance (raw PCM16LE mono
    /// 16kHz) for transcription. Per-turn, not token-streamed — see
    /// docs/ARCHITECTURE.md for why that's an intentional MVP simplification.
    pub async fn transcribe(&self, pcm16_16khz: Vec<u8>) -> Result<String, AiClientError> {
        let resp = self
            .request(reqwest::Method::POST, "/asr/transcribe")
            .header("content-type", "audio/l16;rate=16000")
            .body(pcm16_16khz)
            .send()
            .await?;
        let parsed: TranscribeResponse = Self::check_status(resp).await?.json().await?;
        Ok(parsed.transcript)
    }

    /// Streams synthesized speech (raw PCM16LE mono 22050Hz) chunk by chunk
    /// so the gateway can start forwarding audio to the browser before the
    /// full utterance has finished synthesizing.
    pub async fn synthesize_stream(
        &self,
        text: &str,
    ) -> Result<impl Stream<Item = Result<Bytes, reqwest::Error>>, AiClientError> {
        let resp = self
            .request(reqwest::Method::POST, "/tts/synthesize")
            .json(&SynthesizeRequest {
                text: text.to_string(),
            })
            .send()
            .await?;
        Ok(Self::check_status(resp).await?.bytes_stream())
    }

    pub(crate) async fn check_status(
        resp: reqwest::Response,
    ) -> Result<reqwest::Response, AiClientError> {
        if !resp.status().is_success() {
            let status = resp.status();
            let body = resp.text().await.unwrap_or_default();
            return Err(AiClientError::Status { status, body });
        }
        Ok(resp)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::net::TcpListener;
    use tokio::time::Instant;

    /// A hung ai-service must not block the caller forever: with a client
    /// timeout configured, a request to a server that accepts the TCP
    /// connection but never writes a response back should still error out
    /// once the timeout elapses, instead of hanging indefinitely. This is
    /// what lets `ws_handler.rs` reach `speak_recovery()` on an ai-service
    /// stall rather than blocking the whole session loop.
    #[tokio::test]
    async fn start_session_forwards_api_key_and_template() {
        use axum::{extract::State, http::HeaderMap, routing::post, Json, Router};
        use std::sync::{Arc, Mutex};

        type Captured = Arc<Mutex<Option<(Option<String>, serde_json::Value)>>>;
        let captured: Captured = Arc::new(Mutex::new(None));

        async fn handler(
            State(captured): State<Captured>,
            headers: HeaderMap,
            body: String,
        ) -> Json<serde_json::Value> {
            let key = headers
                .get("x-api-key")
                .and_then(|value| value.to_str().ok())
                .map(str::to_string);
            let parsed = serde_json::from_str(&body).unwrap_or(serde_json::Value::Null);
            *captured.lock().unwrap() = Some((key, parsed));
            Json(serde_json::json!({
                "session_id": "00000000-0000-0000-0000-000000000001",
                "question_text": "hello",
                "session_token": "session-token"
            }))
        }

        let app = Router::new()
            .route("/sessions", post(handler))
            .with_state(captured.clone());
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move {
            axum::serve(listener, app).await.unwrap();
        });

        let client = AiClient::new(format!("http://{addr}"))
            .with_api_key(Some("secret".to_string()))
            .with_template(Some("backend_engineer".to_string()))
            .with_workflow(Some("00000000-0000-0000-0000-000000000002".to_string()));
        let started = client.start_session().await.unwrap();
        assert_eq!(started.question_text, "hello");
        assert_eq!(started.session_token.as_deref(), Some("session-token"));

        let (key, body) = captured.lock().unwrap().clone().expect("request captured");
        assert_eq!(key.as_deref(), Some("secret"));
        assert_eq!(body["template_id"], "backend_engineer");
        assert_eq!(body["workflow_id"], "00000000-0000-0000-0000-000000000002");
        assert_eq!(body["resume_seed"], true);
    }

    #[tokio::test]
    async fn channel_start_forwards_template_and_workflow() {
        use axum::{extract::State, routing::post, Json, Router};
        use std::sync::{Arc, Mutex};

        type Captured = Arc<Mutex<Option<serde_json::Value>>>;
        let captured: Captured = Arc::new(Mutex::new(None));

        async fn handler(
            State(captured): State<Captured>,
            body: String,
        ) -> Json<serde_json::Value> {
            let parsed = serde_json::from_str(&body).unwrap_or(serde_json::Value::Null);
            *captured.lock().unwrap() = Some(parsed);
            Json(serde_json::json!({
                "session_id": "00000000-0000-0000-0000-000000000001",
                "question_text": "hello",
                "template_id": "backend_engineer"
            }))
        }

        let app = Router::new()
            .route("/channels/web/sessions", post(handler))
            .with_state(captured.clone());
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move {
            axum::serve(listener, app).await.unwrap();
        });

        let client = AiClient::new(format!("http://{addr}"))
            .with_template(Some("backend_engineer".to_string()))
            .with_workflow(Some("00000000-0000-0000-0000-000000000002".to_string()));
        let started = client
            .start_channel_session("web", "candidate-1", Some("backend_engineer"))
            .await
            .unwrap();
        assert_eq!(started.question_text, "hello");

        let body = captured.lock().unwrap().clone().expect("request captured");
        assert_eq!(body["template_id"], "backend_engineer");
        assert_eq!(body["workflow_id"], "00000000-0000-0000-0000-000000000002");
    }

    #[tokio::test]
    async fn agent_turn_forwards_session_token() {
        use axum::{extract::State, http::HeaderMap, routing::post, Json, Router};
        use std::sync::{Arc, Mutex};

        type Captured = Arc<Mutex<Option<String>>>;
        let captured: Captured = Arc::new(Mutex::new(None));

        async fn handler(
            State(captured): State<Captured>,
            headers: HeaderMap,
        ) -> Json<serde_json::Value> {
            let token = headers
                .get("x-session-token")
                .and_then(|value| value.to_str().ok())
                .map(str::to_string);
            *captured.lock().unwrap() = token;
            Json(serde_json::json!({"ai_text": "next", "is_complete": false}))
        }

        let app = Router::new()
            .route("/sessions/{id}/turn", post(handler))
            .with_state(captured.clone());
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move {
            axum::serve(listener, app).await.unwrap();
        });

        let client = AiClient::new(format!("http://{addr}"));
        let response = client
            .agent_turn(Uuid::new_v4(), "answer", Some("session-token"))
            .await
            .unwrap();
        assert_eq!(response.ai_text, "next");
        assert_eq!(captured.lock().unwrap().as_deref(), Some("session-token"));
    }

    #[tokio::test]
    async fn request_times_out_instead_of_hanging_forever() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();

        // Accept connections and hold them open without ever responding.
        tokio::spawn(async move {
            while let Ok((socket, _)) = listener.accept().await {
                // Keep the connection alive; never read/write/close it.
                std::mem::forget(socket);
            }
        });

        let short_timeout = Duration::from_millis(200);
        let client = AiClient::with_timeout(format!("http://{addr}"), short_timeout);

        let started = Instant::now();
        let result = client.start_session().await;
        let elapsed = started.elapsed();

        match &result {
            Err(AiClientError::Request(e)) if e.is_timeout() => {}
            other => panic!("expected a timeout error, got: {other:?}"),
        }
        // Generous upper bound (10x the configured timeout) to keep this
        // robust against slow/loaded CI machines while still proving we
        // didn't hang indefinitely.
        assert!(
            elapsed < short_timeout * 10,
            "request took {elapsed:?}, expected it to time out around {short_timeout:?}"
        );
    }
}
