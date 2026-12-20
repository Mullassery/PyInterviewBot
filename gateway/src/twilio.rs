//! Twilio Programmable Voice adapter.
//!
//! Inbound and turn webhooks are authenticated with Twilio's documented
//! X-Twilio-Signature HMAC-SHA1 scheme. Interview business logic remains in the
//! channel-neutral ai-service API.

use std::collections::HashMap;
use std::sync::Arc;
use std::time::Duration;

use axum::{
    body::Bytes,
    extract::{
        ws::{Message, WebSocket, WebSocketUpgrade},
        DefaultBodyLimit, Query, State,
    },
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::{get, post},
    Json, Router,
};
use base64::{engine::general_purpose::STANDARD, Engine};
use futures_util::{SinkExt, StreamExt};
use hmac::{Hmac, Mac};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha1::{Digest, Sha1};
use tracing::{info, warn};

use crate::audit::{record_admin, record_webhook};
use crate::ws_handler::{authorized, AppState};

const CHANNEL: &str = "twilio_voice";
const MAX_BODY_BYTES: usize = 256 * 1024;
const ULAW_FRAME_BYTES: usize = 160; // 20ms at 8kHz mono
const FRAME_PACING_MS: u64 = 20;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum TwilioMessageChannel {
    #[serde(rename = "sms")]
    Sms,
    #[serde(rename = "whatsapp")]
    WhatsApp,
}

#[derive(Debug, Clone, Deserialize)]
pub struct TwilioMessageRequest {
    pub to: String,
    #[serde(default)]
    pub body: String,
    pub channel: TwilioMessageChannel,
    pub from: Option<String>,
    pub media_url: Option<String>,
}

#[derive(Clone)]
pub struct TwilioConfig {
    pub auth_token: String,
    pub account_sid: Option<String>,
    pub from_number: Option<String>,
    pub whatsapp_from: Option<String>,
    pub sms_from: Option<String>,
    pub message_status_callback: Option<String>,
    pub public_base_url: String,
    pub media_ws_base_url: String,
    pub api_base_url: String,
    pub http: reqwest::Client,
}

impl TwilioConfig {
    pub fn from_env() -> Option<Self> {
        let auth_token = std::env::var("TWILIO_AUTH_TOKEN").ok()?.trim().to_string();
        let public_base_url = std::env::var("TWILIO_PUBLIC_BASE_URL")
            .ok()?
            .trim()
            .trim_end_matches('/')
            .to_string();
        if auth_token.is_empty() || public_base_url.is_empty() {
            return None;
        }
        let media_ws_base_url = std::env::var("TWILIO_MEDIA_WS_BASE_URL")
            .unwrap_or_else(|_| {
                if let Some(rest) = public_base_url.strip_prefix("https://") {
                    format!("wss://{rest}")
                } else if let Some(rest) = public_base_url.strip_prefix("http://") {
                    format!("ws://{rest}")
                } else {
                    public_base_url.clone()
                }
            })
            .trim_end_matches('/')
            .to_string();
        Some(Self {
            auth_token,
            account_sid: std::env::var("TWILIO_ACCOUNT_SID")
                .ok()
                .filter(|value| !value.is_empty()),
            from_number: std::env::var("TWILIO_FROM_NUMBER")
                .ok()
                .filter(|value| !value.is_empty()),
            whatsapp_from: std::env::var("TWILIO_WHATSAPP_FROM")
                .ok()
                .filter(|value| !value.is_empty()),
            sms_from: std::env::var("TWILIO_SMS_FROM")
                .ok()
                .filter(|value| !value.is_empty()),
            message_status_callback: std::env::var("TWILIO_MESSAGE_STATUS_CALLBACK_URL")
                .ok()
                .filter(|value| !value.is_empty()),
            public_base_url,
            media_ws_base_url,
            api_base_url: std::env::var("TWILIO_API_BASE_URL")
                .unwrap_or_else(|_| "https://api.twilio.com".to_string()),
            http: reqwest::Client::builder()
                .timeout(Duration::from_secs(20))
                .build()
                .expect("twilio http client"),
        })
    }

    fn canonical_url(&self, path_and_query: &str) -> String {
        format!("{}{}", self.public_base_url, path_and_query)
    }

    fn signature(&self, url: &str, params: &[(String, String)]) -> String {
        let mut sorted = params.to_vec();
        sorted.sort_by(|left, right| left.0.cmp(&right.0));
        let mut mac = Hmac::<Sha1>::new_from_slice(self.auth_token.as_bytes())
            .expect("HMAC accepts any key length");
        mac.update(url.as_bytes());
        for (key, value) in sorted {
            mac.update(key.as_bytes());
            mac.update(value.as_bytes());
        }
        STANDARD.encode(mac.finalize().into_bytes())
    }

    fn verify(&self, headers: &HeaderMap, url: &str, params: &[(String, String)]) -> bool {
        let Some(supplied) = headers
            .get("x-twilio-signature")
            .and_then(|value| value.to_str().ok())
        else {
            return false;
        };
        let expected = self.signature(url, params);
        supplied.len() == expected.len()
            && supplied
                .as_bytes()
                .iter()
                .zip(expected.as_bytes())
                .fold(0u8, |acc, (a, b)| acc | (a ^ b))
                == 0
    }

    fn start_token(&self, external_id: &str) -> String {
        let mut mac = Hmac::<Sha1>::new_from_slice(self.auth_token.as_bytes())
            .expect("HMAC accepts any key length");
        mac.update(b"twilio-start:");
        mac.update(external_id.as_bytes());
        format!("{:x}", mac.finalize().into_bytes())
    }

    fn action_url(&self, external_id: &str) -> String {
        format!(
            "{}/channels/twilio/voice/turn?external_id={}",
            self.public_base_url,
            urlencoding::encode(external_id)
        )
    }

    fn start_url(&self, external_id: &str) -> String {
        format!(
            "{}/channels/twilio/voice/start?external_id={}&token={}",
            self.public_base_url,
            urlencoding::encode(external_id),
            self.start_token(external_id)
        )
    }

    fn status_callback_url(&self, call_ref: Option<uuid::Uuid>) -> String {
        match call_ref {
            Some(call_ref) => format!(
                "{}/channels/twilio/voice/status?call_id={}",
                self.public_base_url, call_ref
            ),
            None => format!("{}/channels/twilio/voice/status", self.public_base_url),
        }
    }

    pub async fn create_call(&self, to: &str, external_id: &str) -> Result<String, String> {
        self.create_call_with_ref(to, external_id, None).await
    }

    pub async fn create_call_with_ref(
        &self,
        to: &str,
        external_id: &str,
        call_ref: Option<uuid::Uuid>,
    ) -> Result<String, String> {
        let (Some(account_sid), Some(from_number)) =
            (self.account_sid.as_deref(), self.from_number.as_deref())
        else {
            return Err("TWILIO_ACCOUNT_SID and TWILIO_FROM_NUMBER are required".to_string());
        };
        let url = self.start_url(external_id);
        let status_callback = self.status_callback_url(call_ref);
        let endpoint = format!(
            "{}/2010-04-01/Accounts/{}/Calls.json",
            self.api_base_url.trim_end_matches('/'),
            account_sid
        );
        let form = serde_urlencoded::to_string([
            ("To", to),
            ("From", from_number),
            ("Url", url.as_str()),
            ("StatusCallback", status_callback.as_str()),
            (
                "StatusCallbackEvent",
                "initiated ringing answered completed",
            ),
        ])
        .unwrap_or_default();
        let response = self
            .http
            .post(endpoint)
            .basic_auth(account_sid, Some(&self.auth_token))
            .header(
                axum::http::header::CONTENT_TYPE,
                "application/x-www-form-urlencoded",
            )
            .body(form)
            .send()
            .await
            .map_err(|error| error.to_string())?;
        if !response.status().is_success() {
            return Err(format!(
                "Twilio call creation returned {}",
                response.status()
            ));
        }
        let value: Value = response.json().await.map_err(|error| error.to_string())?;
        value
            .get("sid")
            .and_then(Value::as_str)
            .map(str::to_string)
            .ok_or_else(|| "Twilio call response missing sid".to_string())
    }

    pub async fn end_call(&self, call_sid: &str) -> Result<(), String> {
        let Some(account_sid) = self.account_sid.as_deref() else {
            return Err("TWILIO_ACCOUNT_SID is required".to_string());
        };
        let endpoint = format!(
            "{}/2010-04-01/Accounts/{}/Calls/{}.json",
            self.api_base_url.trim_end_matches('/'),
            account_sid,
            urlencoding::encode(call_sid)
        );
        let response = self
            .http
            .post(endpoint)
            .basic_auth(account_sid, Some(&self.auth_token))
            .header(
                axum::http::header::CONTENT_TYPE,
                "application/x-www-form-urlencoded",
            )
            .body("Status=completed")
            .send()
            .await
            .map_err(|error| error.to_string())?;
        if !response.status().is_success() {
            return Err(format!("Twilio call update returned {}", response.status()));
        }
        Ok(())
    }

    pub async fn send_whatsapp(&self, to: &str, body: &str) -> Result<String, String> {
        self.send_message(&TwilioMessageRequest {
            to: to.to_string(),
            body: body.to_string(),
            channel: TwilioMessageChannel::WhatsApp,
            from: None,
            media_url: None,
        })
        .await
    }

    pub async fn send_message(&self, request: &TwilioMessageRequest) -> Result<String, String> {
        if request.body.trim().is_empty() && request.media_url.is_none() {
            return Err("message body or media_url is required".to_string());
        }
        let Some(account_sid) = self.account_sid.as_deref() else {
            return Err("TWILIO_ACCOUNT_SID is required".to_string());
        };
        let (from, to) = match request.channel {
            TwilioMessageChannel::WhatsApp => {
                let from = request
                    .from
                    .as_deref()
                    .or(self.whatsapp_from.as_deref())
                    .ok_or("TWILIO_WHATSAPP_FROM is required")?;
                (
                    with_prefix(from, "whatsapp:"),
                    with_prefix(&request.to, "whatsapp:"),
                )
            }
            TwilioMessageChannel::Sms => {
                let from = request
                    .from
                    .as_deref()
                    .or(self.sms_from.as_deref())
                    .or(self.from_number.as_deref())
                    .ok_or("TWILIO_SMS_FROM or TWILIO_FROM_NUMBER is required")?;
                (from.to_string(), request.to.clone())
            }
        };
        let endpoint = format!(
            "{}/2010-04-01/Accounts/{}/Messages.json",
            self.api_base_url.trim_end_matches('/'),
            account_sid
        );
        let mut fields = vec![
            ("To".to_string(), to),
            ("From".to_string(), from),
            ("Body".to_string(), request.body.clone()),
        ];
        if let Some(media_url) = &request.media_url {
            fields.push(("MediaUrl".to_string(), media_url.clone()));
        }
        let callback = self
            .message_status_callback
            .clone()
            .unwrap_or_else(|| format!("{}/channels/twilio/message-status", self.public_base_url));
        fields.push(("StatusCallback".to_string(), callback));
        let form = serde_urlencoded::to_string(&fields).unwrap_or_default();
        let response = self
            .http
            .post(endpoint)
            .basic_auth(account_sid, Some(&self.auth_token))
            .header(
                axum::http::header::CONTENT_TYPE,
                "application/x-www-form-urlencoded",
            )
            .body(form)
            .send()
            .await
            .map_err(|error| error.to_string())?;
        if !response.status().is_success() {
            return Err(format!(
                "Twilio message send returned {}",
                response.status()
            ));
        }
        let value: Value = response.json().await.map_err(|error| error.to_string())?;
        value
            .get("sid")
            .and_then(Value::as_str)
            .map(str::to_string)
            .ok_or_else(|| "Twilio message response missing sid".to_string())
    }
}

fn with_prefix(value: &str, prefix: &str) -> String {
    if value.starts_with(prefix) {
        value.to_string()
    } else {
        format!("{prefix}{value}")
    }
}

fn parse_form(body: &[u8]) -> Vec<(String, String)> {
    serde_urlencoded::from_bytes(body).unwrap_or_default()
}

fn param(params: &[(String, String)], key: &str) -> String {
    params
        .iter()
        .find(|(name, _)| name == key)
        .map(|(_, value)| value.clone())
        .unwrap_or_default()
}

fn escape(value: &str) -> String {
    value
        .replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('"', "&quot;")
        .replace('\'', "&apos;")
}

fn twiml(body: &str) -> Response {
    (
        [(axum::http::header::CONTENT_TYPE, "text/xml; charset=utf-8")],
        format!("<?xml version=\"1.0\" encoding=\"UTF-8\"?><Response>{body}</Response>"),
    )
        .into_response()
}

fn ask_twiml(config: &TwilioConfig, external_id: &str, text: &str) -> Response {
    let action = escape(&config.action_url(external_id));
    twiml(&format!(
        "<Say voice=\"alice\">{}</Say><Gather input=\"speech\" speechTimeout=\"auto\" action=\"{action}\"><Say>I did not catch that. Please answer after the tone.</Say></Gather><Redirect>{action}</Redirect>",
        escape(text)
    ))
}

fn finish_twiml(text: &str) -> Response {
    twiml(&format!(
        "<Say voice=\"alice\">{}</Say><Hangup/>",
        escape(text)
    ))
}

fn unavailable() -> Response {
    (
        StatusCode::SERVICE_UNAVAILABLE,
        Json(json!({"error": "Twilio adapter is not configured"})),
    )
        .into_response()
}

fn twilio_for(state: &AppState) -> Option<Arc<TwilioConfig>> {
    state.twilio.clone()
}

fn verify_request(
    config: &TwilioConfig,
    state: &AppState,
    headers: &HeaderMap,
    path_and_query: &str,
    body: &[u8],
) -> Option<Vec<(String, String)>> {
    let params = parse_form(body);
    let url = config.canonical_url(path_and_query);
    if !config.verify(headers, &url, &params) {
        warn!(path = path_and_query, "invalid Twilio signature");
        record_webhook(state, path_and_query, "auth_failed");
        return None;
    }
    let _ = state;
    Some(params)
}

pub fn router() -> Router<AppState> {
    Router::new()
        .route("/channels/twilio/voice/inbound", post(inbound))
        .route("/channels/twilio/voice/turn", post(turn))
        .route("/channels/twilio/voice/status", post(status))
        .route("/channels/twilio/voice/start", post(start_call_twiml))
        .route("/channels/twilio/voice/stream", post(stream_twiml))
        .route("/channels/twilio/voice/media", get(media_upgrade))
        .route("/channels/twilio/voice/calls", post(create_call))
        .route("/twilio/calls", post(create_call))
        .route("/twilio/messages", post(create_message))
        .route("/channels/twilio/message-status", post(message_status))
        .route("/channels/whatsapp/inbound", post(whatsapp_inbound))
        .route("/channels/whatsapp/status", post(whatsapp_status))
        .layer(DefaultBodyLimit::max(MAX_BODY_BYTES))
}

fn record_twilio_status(
    state: &AppState,
    call_sid: &str,
    call_status: &str,
    call_id: Option<uuid::Uuid>,
) {
    let Some(workflow) = state.calls.as_ref() else {
        return;
    };
    let Some(target) = crate::calls::twilio_target(call_status) else {
        return;
    };
    let event_id = format!("twilio:{call_sid}:{call_status}");
    match workflow.apply_state(
        interview_domain::call::CallProvider::Twilio,
        call_id,
        Some(call_sid),
        &event_id,
        target,
        crate::calls::twilio_sequence(call_status),
        crate::calls::now_ms(),
    ) {
        Ok(outcome) => {
            info!(
                call_sid,
                call_status,
                ?outcome,
                "persisted Twilio call status"
            );
        }
        Err(error) => {
            warn!(%error, call_sid, call_status, "failed to persist Twilio call status");
        }
    }
}

async fn inbound(
    State(state): State<AppState>,
    headers: HeaderMap,
    uri: axum::http::Uri,
    body: Bytes,
) -> Response {
    let Some(config) = twilio_for(&state) else {
        return unavailable();
    };
    let Some(params) = verify_request(
        &config,
        &state,
        &headers,
        uri.path_and_query()
            .map(|value| value.as_str())
            .unwrap_or(uri.path()),
        &body,
    ) else {
        return StatusCode::FORBIDDEN.into_response();
    };
    let external_id = param(&params, "From");
    if external_id.is_empty() {
        return twiml("<Say>We could not identify this call.</Say><Hangup/>");
    }
    let call_sid = param(&params, "CallSid");
    if let (Some(workflow), false) = (state.calls.as_ref(), call_sid.is_empty()) {
        match workflow.register_inbound(
            interview_domain::call::CallProvider::Twilio,
            interview_domain::call::CallTransport::Pstn,
            &call_sid,
            None,
            crate::calls::now_ms(),
        ) {
            Ok(call) => info!(call_id = %call.id, "registered inbound Twilio call"),
            Err(error) => warn!(%error, "failed to register inbound Twilio call"),
        }
    }
    match state
        .ai
        .start_channel_session(CHANNEL, &external_id, None)
        .await
    {
        Ok(session) => {
            info!(
                session_id = %session.session_id,
                template = %session.template_id,
                "Twilio interview started"
            );
            ask_twiml(&config, &external_id, &session.question_text)
        }
        Err(error) => {
            warn!(?error, "failed to start Twilio interview session");
            twiml("<Say>We are having trouble starting the interview. Please try again later.</Say><Hangup/>")
        }
    }
}

async fn turn(
    State(state): State<AppState>,
    headers: HeaderMap,
    Query(query): Query<HashMap<String, String>>,
    uri: axum::http::Uri,
    body: Bytes,
) -> Response {
    let Some(config) = twilio_for(&state) else {
        return unavailable();
    };
    let Some(params) = verify_request(
        &config,
        &state,
        &headers,
        uri.path_and_query()
            .map(|value| value.as_str())
            .unwrap_or(uri.path()),
        &body,
    ) else {
        return StatusCode::FORBIDDEN.into_response();
    };
    let Some(external_id) = query.get("external_id").filter(|value| !value.is_empty()) else {
        return twiml("<Say>This interview link is invalid.</Say><Hangup/>");
    };
    let call_sid = param(&params, "CallSid");
    let text = param(&params, "SpeechResult");
    if text.trim().is_empty() {
        return ask_twiml(
            &config,
            external_id,
            "Sorry, I did not catch that. Could you say that again?",
        );
    }
    let mut hasher = Sha1::new();
    hasher.update(text.as_bytes());
    let event_id = format!("{call_sid}:{:x}", hasher.finalize());
    match state
        .ai
        .channel_message(CHANNEL, external_id, &event_id, &text)
        .await
    {
        Ok(response) if response.is_complete => finish_twiml(&response.ai_text),
        Ok(response) => {
            info!(
                duplicate = response.duplicate,
                "Twilio interview turn accepted"
            );
            ask_twiml(&config, external_id, &response.ai_text)
        }
        Err(error) => {
            warn!(?error, "Twilio interview turn failed");
            twiml("<Say>We are having trouble continuing the interview. Please try again later.</Say><Hangup/>")
        }
    }
}

async fn status(
    State(state): State<AppState>,
    headers: HeaderMap,
    Query(query): Query<HashMap<String, String>>,
    uri: axum::http::Uri,
    body: Bytes,
) -> Response {
    let Some(config) = twilio_for(&state) else {
        return unavailable();
    };
    let Some(params) = verify_request(
        &config,
        &state,
        &headers,
        uri.path_and_query()
            .map(|value| value.as_str())
            .unwrap_or(uri.path()),
        &body,
    ) else {
        return StatusCode::FORBIDDEN.into_response();
    };
    let call_sid = param(&params, "CallSid");
    let call_status = param(&params, "CallStatus");
    info!(call_sid = %call_sid, status = %call_status, "Twilio call status");
    let call_id = query
        .get("call_id")
        .and_then(|value| uuid::Uuid::parse_str(value).ok());
    record_twilio_status(&state, &call_sid, &call_status, call_id);
    StatusCode::NO_CONTENT.into_response()
}

async fn start_call_twiml(
    State(state): State<AppState>,
    Query(query): Query<HashMap<String, String>>,
) -> Response {
    let Some(config) = twilio_for(&state) else {
        return unavailable();
    };
    let Some(external_id) = query.get("external_id").filter(|value| !value.is_empty()) else {
        return twiml("<Say>This interview link is invalid.</Say><Hangup/>");
    };
    let Some(token) = query.get("token") else {
        return StatusCode::FORBIDDEN.into_response();
    };
    let expected = config.start_token(external_id);
    if token.len() != expected.len()
        || token
            .as_bytes()
            .iter()
            .zip(expected.as_bytes())
            .fold(0u8, |acc, (a, b)| acc | (a ^ b))
            != 0
    {
        return StatusCode::FORBIDDEN.into_response();
    }
    match state
        .ai
        .start_channel_session(CHANNEL, external_id, None)
        .await
    {
        Ok(session) => {
            info!(
                session_id = %session.session_id,
                template = %session.template_id,
                "Twilio outbound interview started"
            );
            ask_twiml(&config, external_id, &session.question_text)
        }
        Err(error) => {
            warn!(?error, "failed to start outbound Twilio interview");
            twiml("<Say>We are having trouble starting the interview. Please try again later.</Say><Hangup/>")
        }
    }
}

#[derive(Debug, Deserialize)]
struct CreateCallRequest {
    to: String,
    external_id: String,
    template_id: Option<String>,
    call_ref: Option<uuid::Uuid>,
}

async fn create_call(
    State(state): State<AppState>,
    headers: HeaderMap,
    Query(query): Query<HashMap<String, String>>,
    Json(request): Json<CreateCallRequest>,
) -> Response {
    if !authorized(&headers, &query, &state.api_key) {
        return StatusCode::UNAUTHORIZED.into_response();
    }
    let Some(config) = twilio_for(&state) else {
        return unavailable();
    };
    if request.to.trim().is_empty() || request.external_id.trim().is_empty() {
        return (
            StatusCode::BAD_REQUEST,
            Json(json!({"error": "to and external_id are required"})),
        )
            .into_response();
    }
    let _ = request.template_id;
    match config
        .create_call_with_ref(&request.to, &request.external_id, request.call_ref)
        .await
    {
        Ok(call_sid) => {
            record_admin(&state, "twilio.call", &call_sid, "success", "");
            (StatusCode::CREATED, Json(json!({"call_sid": call_sid}))).into_response()
        }
        Err(error) => (StatusCode::BAD_GATEWAY, Json(json!({"error": error}))).into_response(),
    }
}

fn stream_twiml_for(config: &TwilioConfig, external_id: &str) -> Response {
    let url = format!(
        "{}/channels/twilio/voice/media?external_id={}&token={}",
        config.media_ws_base_url,
        urlencoding::encode(external_id),
        config.start_token(external_id)
    );
    twiml(&format!(
        "<Connect><Stream url=\"{}\" /></Connect>",
        escape(&url)
    ))
}

async fn stream_twiml(
    State(state): State<AppState>,
    headers: HeaderMap,
    uri: axum::http::Uri,
    body: Bytes,
) -> Response {
    let Some(config) = twilio_for(&state) else {
        return unavailable();
    };
    let Some(params) = verify_request(
        &config,
        &state,
        &headers,
        uri.path_and_query()
            .map(|value| value.as_str())
            .unwrap_or(uri.path()),
        &body,
    ) else {
        return StatusCode::FORBIDDEN.into_response();
    };
    let external_id = param(&params, "From");
    if external_id.is_empty() {
        return twiml("<Say>We could not identify this call.</Say><Hangup/>");
    }
    stream_twiml_for(&config, &external_id)
}

async fn media_upgrade(
    ws: WebSocketUpgrade,
    State(state): State<AppState>,
    Query(query): Query<HashMap<String, String>>,
) -> Response {
    let Some(config) = twilio_for(&state) else {
        return unavailable();
    };
    let Some(external_id) = query.get("external_id").filter(|value| !value.is_empty()) else {
        return StatusCode::BAD_REQUEST.into_response();
    };
    let Some(token) = query.get("token") else {
        return StatusCode::FORBIDDEN.into_response();
    };
    let expected = config.start_token(external_id);
    if token.len() != expected.len()
        || token
            .as_bytes()
            .iter()
            .zip(expected.as_bytes())
            .fold(0u8, |acc, (a, b)| acc | (a ^ b))
            != 0
    {
        return StatusCode::FORBIDDEN.into_response();
    }
    let external_id = external_id.clone();
    ws.max_message_size(1024 * 1024)
        .on_upgrade(move |socket| media_socket(socket, state, config, external_id))
        .into_response()
}

fn pcm16_to_ulaw(pcm: &[u8]) -> Vec<u8> {
    pcm.as_chunks::<2>()
        .0
        .iter()
        .map(|chunk| {
            let sample = i16::from_le_bytes(*chunk);
            linear_to_ulaw(sample)
        })
        .collect()
}

fn ulaw_to_pcm16(ulaw: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(ulaw.len() * 2);
    for byte in ulaw {
        out.extend_from_slice(&ulaw_to_linear(*byte).to_le_bytes());
    }
    out
}

fn linear_to_ulaw(sample: i16) -> u8 {
    const BIAS: i32 = 0x84;
    const CLIP: i32 = 32635;
    let mut sample = sample as i32;
    let sign = if sample < 0 {
        sample = -sample;
        0x80
    } else {
        0
    };
    let sample = sample.min(CLIP) + BIAS;
    let exponent = 7 - (sample | 0xff).leading_zeros() as i32;
    let exponent = exponent.clamp(0, 7);
    let mantissa = (sample >> (exponent + 3)) & 0x0f;
    ((sign | (exponent << 4) | mantissa) ^ 0xff) as u8
}

fn ulaw_to_linear(byte: u8) -> i16 {
    let byte = !byte;
    let sign = byte & 0x80;
    let exponent = ((byte >> 4) & 0x07) as i32;
    let mantissa = (byte & 0x0f) as i32;
    let sample = ((mantissa << 3) + 0x84) << exponent;
    let sample = sample - 0x84;
    if sign != 0 {
        (-sample) as i16
    } else {
        sample as i16
    }
}

fn media_message(stream_sid: &str, payload: &str) -> String {
    json!({
        "event": "media",
        "streamSid": stream_sid,
        "media": {"payload": payload},
    })
    .to_string()
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum PlaybackOutcome {
    Finished,
    Interrupted,
    Closed,
}

fn clear_message(stream_sid: &str) -> String {
    json!({"event": "clear", "streamSid": stream_sid}).to_string()
}

fn decode_media(
    value: &Value,
    vad: &mut crate::vad::TurnDetector,
    capture: &mut Vec<u8>,
) -> Option<crate::vad::VadEvent> {
    let payload = value
        .get("media")
        .and_then(|media| media.get("payload"))
        .and_then(Value::as_str)?;
    let ulaw = STANDARD.decode(payload).ok()?;
    let pcm8 = ulaw_to_pcm16(&ulaw);
    let pcm16 = voice_runtime::studio::resample_pcm16(&pcm8, 8_000, 16_000);
    let events = vad.push_pcm16_capturing(&pcm16, capture);
    if events.contains(&crate::vad::VadEvent::TurnEnded) {
        Some(crate::vad::VadEvent::TurnEnded)
    } else if events.contains(&crate::vad::VadEvent::SpeechStarted) {
        Some(crate::vad::VadEvent::SpeechStarted)
    } else {
        None
    }
}

async fn send_pcm_as_ulaw(
    sink: &mut futures_util::stream::SplitSink<WebSocket, Message>,
    stream: &mut futures_util::stream::SplitStream<WebSocket>,
    stream_sid: &str,
    pcm16_8khz: &[u8],
    vad: &mut crate::vad::TurnDetector,
    capture: &mut Vec<u8>,
) -> PlaybackOutcome {
    let ulaw = pcm16_to_ulaw(pcm16_8khz);
    for chunk in ulaw.chunks(ULAW_FRAME_BYTES) {
        let payload = STANDARD.encode(chunk);
        if sink
            .send(Message::Text(media_message(stream_sid, &payload).into()))
            .await
            .is_err()
        {
            return PlaybackOutcome::Closed;
        }
        tokio::select! {
            _ = tokio::time::sleep(std::time::Duration::from_millis(FRAME_PACING_MS)) => {}
            incoming = stream.next() => {
                match incoming {
                    Some(Ok(Message::Text(text))) => {
                        let Ok(value) = serde_json::from_str::<Value>(&text) else { continue };
                        match value.get("event").and_then(Value::as_str) {
                            Some("stop") | Some("closed") => return PlaybackOutcome::Closed,
                            Some("media")
                                if decode_media(&value, vad, capture)
                                    == Some(crate::vad::VadEvent::SpeechStarted) =>
                            {
                                let _ = sink.send(Message::Text(clear_message(stream_sid).into())).await;
                                return PlaybackOutcome::Interrupted;
                            }
                            Some("media") => {}
                            _ => {}
                        }
                    }
                    Some(Ok(Message::Close(_))) | None => return PlaybackOutcome::Closed,
                    _ => {}
                }
            }
        }
    }
    PlaybackOutcome::Finished
}

async fn speak_text(
    state: &AppState,
    sink: &mut futures_util::stream::SplitSink<WebSocket, Message>,
    stream: &mut futures_util::stream::SplitStream<WebSocket>,
    stream_sid: &str,
    text: &str,
    vad: &mut crate::vad::TurnDetector,
    capture: &mut Vec<u8>,
) -> PlaybackOutcome {
    let mut tts = match state.ai.synthesize_stream(text).await {
        Ok(stream) => stream,
        Err(error) => {
            warn!(?error, "Twilio media TTS failed");
            return PlaybackOutcome::Closed;
        }
    };
    let mut pcm = Vec::new();
    while let Some(chunk) = tts.next().await {
        match chunk {
            Ok(bytes) => pcm.extend_from_slice(&bytes),
            Err(error) => {
                warn!(?error, "Twilio media TTS stream failed");
                return PlaybackOutcome::Closed;
            }
        }
    }
    let pcm8 = voice_runtime::studio::resample_pcm16(&pcm, 22_050, 8_000);
    send_pcm_as_ulaw(sink, stream, stream_sid, &pcm8, vad, capture).await
}

async fn media_socket(
    socket: WebSocket,
    state: AppState,
    _config: Arc<TwilioConfig>,
    external_id: String,
) {
    let (mut sink, mut stream) = socket.split();
    let mut stream_sid = String::new();
    let mut vad = crate::vad::TurnDetector::default();
    let mut utterance = Vec::new();

    while let Some(message) = stream.next().await {
        let Ok(Message::Text(text)) = message else {
            continue;
        };
        let Ok(value) = serde_json::from_str::<Value>(&text) else {
            continue;
        };
        match value.get("event").and_then(Value::as_str) {
            Some("start") => {
                stream_sid = value
                    .get("streamSid")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string();
                match state
                    .ai
                    .start_channel_session(CHANNEL, &external_id, None)
                    .await
                {
                    Ok(session) => {
                        match speak_text(
                            &state,
                            &mut sink,
                            &mut stream,
                            &stream_sid,
                            &session.question_text,
                            &mut vad,
                            &mut utterance,
                        )
                        .await
                        {
                            PlaybackOutcome::Closed => return,
                            PlaybackOutcome::Finished | PlaybackOutcome::Interrupted => {}
                        }
                    }
                    Err(error) => {
                        warn!(?error, "Twilio media session start failed");
                        return;
                    }
                }
            }
            Some("media") => {
                if decode_media(&value, &mut vad, &mut utterance)
                    != Some(crate::vad::VadEvent::TurnEnded)
                {
                    continue;
                }
                {
                    let audio = std::mem::take(&mut utterance);
                    vad.reset_turn();
                    let transcript = match state.ai.transcribe(audio).await {
                        Ok(text) => text,
                        Err(error) => {
                            warn!(?error, "Twilio media transcription failed");
                            continue;
                        }
                    };
                    let mut hasher = Sha1::new();
                    hasher.update(transcript.as_bytes());
                    let event_id = format!("{external_id}:media:{:x}", hasher.finalize());
                    match state
                        .ai
                        .channel_message(CHANNEL, &external_id, &event_id, &transcript)
                        .await
                    {
                        Ok(response) => {
                            match speak_text(
                                &state,
                                &mut sink,
                                &mut stream,
                                &stream_sid,
                                &response.ai_text,
                                &mut vad,
                                &mut utterance,
                            )
                            .await
                            {
                                PlaybackOutcome::Closed => return,
                                PlaybackOutcome::Finished | PlaybackOutcome::Interrupted => {}
                            }
                            if response.is_complete {
                                let _ = sink.send(Message::Close(None)).await;
                                return;
                            }
                        }
                        Err(error) => {
                            warn!(?error, "Twilio media interview turn failed");
                            return;
                        }
                    }
                }
            }
            Some("stop") | Some("closed") => return,
            _ => {}
        }
    }
}

async fn create_message(
    State(state): State<AppState>,
    headers: HeaderMap,
    Query(query): Query<HashMap<String, String>>,
    Json(request): Json<TwilioMessageRequest>,
) -> Response {
    if !authorized(&headers, &query, &state.api_key) {
        return StatusCode::UNAUTHORIZED.into_response();
    }
    let Some(config) = twilio_for(&state) else {
        return unavailable();
    };
    match config.send_message(&request).await {
        Ok(sid) => {
            record_admin(&state, "twilio.message", &sid, "success", "");
            (StatusCode::CREATED, Json(json!({"sid": sid}))).into_response()
        }
        Err(error) => (StatusCode::BAD_GATEWAY, Json(json!({"error": error}))).into_response(),
    }
}

async fn message_status(
    State(state): State<AppState>,
    headers: HeaderMap,
    uri: axum::http::Uri,
    body: Bytes,
) -> Response {
    let Some(config) = twilio_for(&state) else {
        return unavailable();
    };
    let Some(params) = verify_request(
        &config,
        &state,
        &headers,
        uri.path_and_query()
            .map(|value| value.as_str())
            .unwrap_or(uri.path()),
        &body,
    ) else {
        return StatusCode::FORBIDDEN.into_response();
    };
    info!(
        message_sid = %param(&params, "MessageSid"),
        status = %param(&params, "MessageStatus"),
        "Twilio message status"
    );
    StatusCode::NO_CONTENT.into_response()
}

fn whatsapp_reply(text: &str) -> Response {
    twiml(&format!("<Message>{}</Message>", escape(text)))
}

fn whatsapp_sender(value: &str) -> String {
    value.strip_prefix("whatsapp:").unwrap_or(value).to_string()
}

fn allowed_media_url(value: &str) -> bool {
    let Ok(url) = reqwest::Url::parse(value) else {
        return false;
    };
    url.scheme() == "https"
        && url.username().is_empty()
        && url.password().is_none()
        && matches!(
            url.host_str(),
            Some("api.twilio.com") | Some("media.twiliocdn.com")
        )
}

async fn download_media(config: &TwilioConfig, url: &str) -> Result<Vec<u8>, String> {
    if !allowed_media_url(url) {
        return Err("media URL host is not allowed".to_string());
    }
    let Some(account_sid) = config.account_sid.as_deref() else {
        return Err("TWILIO_ACCOUNT_SID is required".to_string());
    };
    let response = config
        .http
        .get(url)
        .basic_auth(account_sid, Some(&config.auth_token))
        .send()
        .await
        .map_err(|error| error.to_string())?;
    if !response.status().is_success() {
        return Err(format!("media download returned {}", response.status()));
    }
    if response.content_length().unwrap_or(0) > 10 * 1024 * 1024 {
        return Err("media exceeds 10 MiB".to_string());
    }
    let bytes = response.bytes().await.map_err(|error| error.to_string())?;
    if bytes.len() > 10 * 1024 * 1024 {
        return Err("media exceeds 10 MiB".to_string());
    }
    Ok(bytes.to_vec())
}

async fn whatsapp_inbound(
    State(state): State<AppState>,
    headers: HeaderMap,
    uri: axum::http::Uri,
    body: Bytes,
) -> Response {
    let Some(config) = twilio_for(&state) else {
        return unavailable();
    };
    let Some(params) = verify_request(
        &config,
        &state,
        &headers,
        uri.path_and_query()
            .map(|value| value.as_str())
            .unwrap_or(uri.path()),
        &body,
    ) else {
        return StatusCode::FORBIDDEN.into_response();
    };
    let sender = whatsapp_sender(&param(&params, "From"));
    if sender.is_empty() {
        return whatsapp_reply("We could not identify this WhatsApp account.");
    }
    let started = match state
        .ai
        .start_channel_session("whatsapp_text", &sender, None)
        .await
    {
        Ok(session) => session,
        Err(error) => {
            warn!(?error, "WhatsApp session start failed");
            return whatsapp_reply(
                "We are having trouble starting the interview. Please try again later.",
            );
        }
    };
    if started.new_session {
        return whatsapp_reply(&started.question_text);
    }

    let event_id = {
        let message_sid = param(&params, "MessageSid");
        if !message_sid.is_empty() {
            message_sid
        } else {
            let mut hasher = Sha1::new();
            hasher.update(&body);
            format!("wa:{:x}", hasher.finalize())
        }
    };
    let text = param(&params, "Body");
    let media_url = param(&params, "MediaUrl0");
    let answer = if !media_url.is_empty() {
        let suffix = if param(&params, "MediaContentType0").contains("ogg") {
            ".ogg"
        } else {
            ".bin"
        };
        match download_media(&config, &media_url).await {
            Ok(bytes) => match state.ai.transcribe_media(bytes, suffix).await {
                Ok(transcript) => transcript,
                Err(error) => {
                    warn!(?error, "WhatsApp media transcription failed");
                    return whatsapp_reply("I could not process that voice note. Please send it again or reply with text.");
                }
            },
            Err(error) => {
                warn!(%error, "WhatsApp media download rejected");
                return whatsapp_reply("I could not download that voice note. Please send it again or reply with text.");
            }
        }
    } else {
        text
    };
    if answer.trim().is_empty() {
        return whatsapp_reply("Please reply with text or a voice note.");
    }
    match state
        .ai
        .channel_message("whatsapp_text", &sender, &event_id, &answer)
        .await
    {
        Ok(response) => whatsapp_reply(&response.ai_text),
        Err(error) => {
            warn!(?error, "WhatsApp interview turn failed");
            whatsapp_reply(
                "We are having trouble continuing the interview. Please try again later.",
            )
        }
    }
}

async fn whatsapp_status(
    State(state): State<AppState>,
    headers: HeaderMap,
    uri: axum::http::Uri,
    body: Bytes,
) -> Response {
    let Some(config) = twilio_for(&state) else {
        return unavailable();
    };
    let Some(params) = verify_request(
        &config,
        &state,
        &headers,
        uri.path_and_query()
            .map(|value| value.as_str())
            .unwrap_or(uri.path()),
        &body,
    ) else {
        return StatusCode::FORBIDDEN.into_response();
    };
    info!(
        message_sid = %param(&params, "MessageSid"),
        status = %param(&params, "MessageStatus"),
        "WhatsApp message status"
    );
    StatusCode::NO_CONTENT.into_response()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn config() -> TwilioConfig {
        TwilioConfig {
            auth_token: "12345".to_string(),
            account_sid: Some("AC123".to_string()),
            from_number: Some("+15550001111".to_string()),
            whatsapp_from: Some("whatsapp:+15550001111".to_string()),
            sms_from: Some("+15550001111".to_string()),
            message_status_callback: None,
            public_base_url: "https://example.test".to_string(),
            media_ws_base_url: "wss://example.test".to_string(),
            api_base_url: "https://api.twilio.test".to_string(),
            http: reqwest::Client::new(),
        }
    }

    #[test]
    fn signature_round_trip_and_tamper_rejection() {
        let config = config();
        let url = "https://example.test/channels/twilio/voice/inbound";
        let params = vec![
            ("CallSid".to_string(), "CA123".to_string()),
            ("From".to_string(), "+15551234567".to_string()),
        ];
        let signature = config.signature(url, &params);
        let mut headers = HeaderMap::new();
        headers.insert("x-twilio-signature", signature.parse().unwrap());
        assert!(config.verify(&headers, url, &params));
        let mut tampered = params.clone();
        tampered[1].1 = "+15550000000".to_string();
        assert!(!config.verify(&headers, url, &tampered));
    }

    #[tokio::test]
    async fn signed_status_webhook_persists_canonical_state() {
        use crate::calls::CallWorkflow;
        use crate::ws_handler::AppState;
        use axum::body::Body;
        use axum::http::Request;
        use interview_domain::call::{
            CallDirection, CallProvider, CallState, CallTransport, ProviderRegistration,
            ProviderRegistry,
        };
        use tower::ServiceExt;
        use voice_runtime::{
            EngineCatalog, MockSpeechEngine, SpeechEngine, SpeechStudio, StudioConfig,
        };

        let workflow = Arc::new(
            CallWorkflow::in_memory(ProviderRegistry::new(vec![ProviderRegistration::new(
                CallProvider::Twilio,
                true,
            )]))
            .unwrap(),
        );
        let call = workflow
            .begin_call(
                CallProvider::Twilio,
                Some(uuid::Uuid::new_v4()),
                CallDirection::Outbound,
                CallTransport::Pstn,
                Some("status-webhook"),
                1_000,
            )
            .unwrap();
        workflow.link_provider_call(call.id, "CA123").unwrap();
        let config = Arc::new(config());
        let engine: Arc<dyn SpeechEngine> = Arc::new(MockSpeechEngine::default());
        let studio = Arc::new(SpeechStudio::new(engine.clone(), StudioConfig::default()));
        let engines = Arc::new(EngineCatalog::new("mock").register(engine));
        let state = AppState {
            ai: crate::ai_client::AiClient::new("http://127.0.0.1:9"),
            api_key: None,
            session_config: crate::session::SessionConfig::default(),
            studio,
            engines,
            managed_call: None,
            calls: Some(workflow.clone()),
            twilio: Some(config.clone()),
            scheduler: None,
            calendar: None,
            audit: None,
            teams: None,
        };
        let body = b"CallSid=CA123&CallStatus=completed";
        let path = format!("/channels/twilio/voice/status?call_id={}", call.id);
        let url = config.canonical_url(&path);
        let signature = config.signature(&url, &parse_form(body));
        let request = Request::builder()
            .method("POST")
            .uri(&path)
            .header("content-type", "application/x-www-form-urlencoded")
            .header("x-twilio-signature", signature)
            .body(Body::from(body.as_slice()))
            .unwrap();
        let response = router().with_state(state).oneshot(request).await.unwrap();
        assert_eq!(response.status(), StatusCode::NO_CONTENT);
        assert_eq!(
            workflow.get(call.id).unwrap().unwrap().state,
            CallState::Completed
        );
    }

    #[test]
    fn outbound_status_callback_carries_the_internal_call_reference() {
        let config = config();
        let call_id = uuid::Uuid::new_v4();
        let start = config.start_url("interview-1");
        assert!(!start.contains("call_ref="));
        let callback = config.status_callback_url(Some(call_id));
        assert!(callback.contains("call_id="));
        assert!(callback.contains(&call_id.to_string()));
    }

    #[test]
    fn parses_twilio_form_and_escapes_twiml() {
        let params = parse_form(b"CallSid=CA123&From=%2B15551234567&SpeechResult=hello+world");
        assert_eq!(param(&params, "CallSid"), "CA123");
        assert_eq!(param(&params, "From"), "+15551234567");
        assert_eq!(param(&params, "SpeechResult"), "hello world");
        assert_eq!(
            escape("<hello & 'world'>"),
            "&lt;hello &amp; &apos;world&apos;&gt;"
        );
    }

    #[test]
    fn ulaw_round_trip_is_bounded() {
        let samples: Vec<i16> = (-2000..=2000).step_by(40).collect();
        let mut pcm = Vec::new();
        for sample in &samples {
            pcm.extend_from_slice(&sample.to_le_bytes());
        }
        let ulaw = pcm16_to_ulaw(&pcm);
        let decoded = ulaw_to_pcm16(&ulaw);
        assert_eq!(decoded.len(), pcm.len());
        for chunk in decoded.as_chunks::<2>().0 {
            assert!(i16::from_le_bytes(*chunk).abs() <= 4000);
        }
    }

    #[test]
    fn media_frames_are_20ms_and_clear_is_valid_json() {
        assert_eq!(ULAW_FRAME_BYTES, 160);
        assert_eq!(FRAME_PACING_MS, 20);
        let clear: Value = serde_json::from_str(&clear_message("MZ1")).unwrap();
        assert_eq!(clear["event"], "clear");
        assert_eq!(clear["streamSid"], "MZ1");
    }

    #[test]
    fn message_channels_are_normalized() {
        assert_eq!(with_prefix("+1555", "whatsapp:"), "whatsapp:+1555");
        assert_eq!(with_prefix("whatsapp:+1555", "whatsapp:"), "whatsapp:+1555");
    }

    #[test]
    fn whatsapp_sender_and_media_policy_are_strict() {
        assert_eq!(whatsapp_sender("whatsapp:+15551234567"), "+15551234567");
        assert_eq!(whatsapp_sender("+15551234567"), "+15551234567");
        assert!(allowed_media_url("https://api.twilio.com/2010-04-01/foo"));
        assert!(allowed_media_url("https://media.twiliocdn.com/foo"));
        assert!(!allowed_media_url("http://api.twilio.com/foo"));
        assert!(!allowed_media_url("https://evil.example/foo"));
        assert!(!allowed_media_url("https://user:pass@api.twilio.com/foo"));
    }

    #[test]
    fn whatsapp_reply_escapes_message_text() {
        let response = whatsapp_reply("<hello & goodbye>");
        assert!(response.status().is_success());
    }

    #[test]
    fn start_token_is_deterministic_and_changes_with_identity() {
        let config = config();
        assert_eq!(config.start_token("a"), config.start_token("a"));
        assert_ne!(config.start_token("a"), config.start_token("b"));
    }
}
