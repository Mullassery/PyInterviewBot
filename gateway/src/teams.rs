//! HTTP surface and ai-service bridge for the Teams adapter.
//!
//! The caller's key picks the Teams connection, and each connection has its own
//! ai-service key. Teams never falls back to the gateway's shared keys.

use std::collections::HashMap;
use std::sync::Arc;
use std::time::Duration;

use axum::{
    body::Bytes,
    extract::{DefaultBodyLimit, Path, Query, State},
    http::{header, HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::{get, post, put},
    Json, Router,
};
use chrono::{DateTime, Utc};
use interview_domain::meeting::{MeetingTranscript, TranscriptUnavailable};
use reqwest::Method;
use serde::de::DeserializeOwned;
use serde::Deserialize;
use serde_json::{json, Value};
use teams_adapter::bot::BotRejection;
use teams_adapter::config::TeamsConfig;
use teams_adapter::graph::GraphError;
use teams_adapter::host::{
    HostError, HostFuture, InterviewHost, Reply, SessionRequest, SessionStarted,
};
use teams_adapter::service::{ChatRequest, MeetingRequest, TeamsError, TeamsService};
use teams_adapter::store::TeamsStore;
use tracing::{error, info, warn};

use crate::ai_client::{AiClient, AiClientError, ChannelMessageResponse, ChannelSessionResponse};
use crate::audit::AuditStore;
use crate::ws_handler::AppState;

/// Nobody waits on the line, and giving up early could repeat a model turn.
const HOST_TIMEOUT: Duration = Duration::from_secs(120);
const WEBHOOK_LIMIT: usize = 1024 * 1024;

struct AiHost {
    clients: HashMap<String, AiClient>,
    audit: Option<Arc<AuditStore>>,
}

impl AiHost {
    async fn send(
        &self,
        connection: &str,
        method: Method,
        path: &str,
        body: Option<Value>,
    ) -> Result<reqwest::Response, HostError> {
        let client = self
            .clients
            .get(connection)
            .ok_or(HostError::Refused(404))?;
        let mut request = client.request(method, path);
        if let Some(body) = body {
            request = request.json(&body);
        }
        let response = request.send().await.map_err(|_| HostError::Unavailable)?;
        AiClient::check_status(response)
            .await
            .map_err(|error| match error {
                AiClientError::Status { status, .. }
                    if status.is_client_error() && !matches!(status.as_u16(), 408 | 429) =>
                {
                    HostError::Refused(status.as_u16())
                }
                _ => HostError::Unavailable,
            })
    }

    async fn post<T: DeserializeOwned>(
        &self,
        connection: &str,
        path: &str,
        body: Value,
    ) -> Result<T, HostError> {
        self.send(connection, Method::POST, path, Some(body))
            .await?
            .json()
            .await
            .map_err(|_| HostError::Unavailable)
    }
}

impl InterviewHost for AiHost {
    fn start<'a>(
        &'a self,
        connection: &'a str,
        request: SessionRequest<'a>,
    ) -> HostFuture<'a, SessionStarted> {
        Box::pin(async move {
            let body = json!({
                "external_id": request.external_id,
                "template_id": request.template_id,
                "workflow_id": request.workflow_id,
                "mode": if request.observed { "observed" } else { "conducted" },
                "candidate_name": request.candidate_name,
            });
            let started: ChannelSessionResponse = self
                .post(connection, "/channels/teams/sessions", body)
                .await?;
            Ok(SessionStarted {
                session_id: started.session_id.to_string(),
                question: started.question_text,
            })
        })
    }

    fn message<'a>(
        &'a self,
        connection: &'a str,
        external_id: &'a str,
        event_id: &'a str,
        text: &'a str,
    ) -> HostFuture<'a, Reply> {
        Box::pin(async move {
            let body = json!({"external_id": external_id, "event_id": event_id, "text": text});
            let reply: ChannelMessageResponse = self
                .post(connection, "/channels/teams/messages", body)
                .await?;
            Ok(Reply {
                text: reply.ai_text,
                complete: reply.is_complete,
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
            let body = json!({
                "external_id": external_id,
                "consent_recorded": true,
                "transcript": transcript,
            });
            self.send(
                connection,
                Method::POST,
                "/channels/teams/transcripts",
                Some(body),
            )
            .await
            .map(drop)
        })
    }

    fn transcript_unavailable<'a>(
        &'a self,
        connection: &'a str,
        external_id: &'a str,
        reason: TranscriptUnavailable,
    ) -> HostFuture<'a, ()> {
        Box::pin(async move {
            let body = json!({"external_id": external_id, "reason": reason});
            self.send(
                connection,
                Method::POST,
                "/channels/teams/transcripts/status",
                Some(body),
            )
            .await
            .map(drop)
        })
    }

    fn delete_session<'a>(
        &'a self,
        connection: &'a str,
        session_id: &'a str,
    ) -> HostFuture<'a, ()> {
        Box::pin(async move {
            let path = format!("/sessions/{}", urlencoding::encode(session_id));
            self.send(connection, Method::DELETE, &path, None)
                .await
                .map(drop)
        })
    }

    fn audit(&self, connection: &str, action: &str, target: &str, outcome: &str, detail: &str) {
        if let Some(store) = &self.audit {
            let actor = format!("teams:{connection}");
            if let Err(error) = store.record(action, &actor, target, outcome, detail) {
                warn!(%error, "failed to write audit event");
            }
        }
    }
}

/// A configuration error turns Teams off and leaves the other channels alone.
pub fn from_env(ai_service_url: &str, audit: Option<Arc<AuditStore>>) -> Option<Arc<TeamsService>> {
    let config = match TeamsConfig::from_env() {
        Ok(config) => config?,
        Err(error) => {
            error!(%error, "Teams is disabled");
            return None;
        }
    };
    match build(config, ai_service_url, audit) {
        Ok(service) => {
            info!("Teams adapter enabled");
            Some(Arc::new(service))
        }
        Err(error) => {
            error!(%error, "Teams is disabled");
            None
        }
    }
}

fn build(
    config: TeamsConfig,
    ai_service_url: &str,
    audit: Option<Arc<AuditStore>>,
) -> Result<TeamsService, String> {
    let clients = config
        .connections
        .iter()
        .map(|connection| {
            let client = AiClient::with_timeout(ai_service_url, HOST_TIMEOUT)
                .with_api_key(Some(connection.ai_service_api_key.expose().to_string()));
            (connection.id.clone(), client)
        })
        .collect();
    let store = TeamsStore::open(&config.db_path)?;
    TeamsService::new(config, store, Arc::new(AiHost { clients, audit }))
}

struct ApiError(StatusCode, String);

impl IntoResponse for ApiError {
    fn into_response(self) -> Response {
        (self.0, Json(json!({"error": self.1}))).into_response()
    }
}

impl From<TeamsError> for ApiError {
    fn from(error: TeamsError) -> Self {
        let status = match &error {
            TeamsError::NotFound => StatusCode::NOT_FOUND,
            TeamsError::Invalid(_) => StatusCode::BAD_REQUEST,
            TeamsError::Conflict(_) => StatusCode::CONFLICT,
            TeamsError::Graph(GraphError::Transient(_))
            | TeamsError::Host(HostError::Unavailable) => StatusCode::SERVICE_UNAVAILABLE,
            TeamsError::Graph(_) | TeamsError::Host(_) => StatusCode::BAD_GATEWAY,
            TeamsError::Store(source) => {
                error!(%source, "Teams state store failed");
                StatusCode::INTERNAL_SERVER_ERROR
            }
        };
        Self(status, error.to_string())
    }
}

type ApiResult = Result<Response, ApiError>;

/// The service and the connection that the bearer key belongs to.
fn access(state: &AppState, headers: &HeaderMap) -> Result<(Arc<TeamsService>, String), ApiError> {
    let service = state.teams.clone().ok_or_else(|| {
        ApiError(
            StatusCode::SERVICE_UNAVAILABLE,
            "Teams is not configured".into(),
        )
    })?;
    let connection = headers
        .get(header::AUTHORIZATION)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.strip_prefix("Bearer "))
        .and_then(|key| service.authenticate(key))
        .map(str::to_string)
        .ok_or_else(|| ApiError(StatusCode::UNAUTHORIZED, "unauthorized".into()))?;
    Ok((service, connection))
}

fn parse<T: DeserializeOwned>(body: &Bytes) -> Result<T, ApiError> {
    serde_json::from_slice(body)
        .map_err(|error| ApiError(StatusCode::BAD_REQUEST, error.to_string()))
}

pub fn router() -> Router<AppState> {
    Router::new()
        .route("/channels/teams/meetings", post(create_meeting))
        .route("/channels/teams/chats", post(create_chat))
        .route(
            "/channels/teams/interviews/{id}",
            get(get_interview).delete(delete_interview),
        )
        .route("/channels/teams/interviews/{id}/time", put(move_meeting))
        .route("/channels/teams/interviews/{id}/cancel", post(cancel))
        .route("/channels/teams/interviews/{id}/consent", put(consent))
        .route("/channels/teams/interviews/{id}/messages", post(notify))
        .route("/channels/teams/dead-letters", get(dead_letters))
        .route(
            "/channels/teams/dead-letters/{id}/retry",
            post(retry_dead_letter),
        )
        .route("/channels/teams/health", get(health))
        .route(
            "/channels/teams/notifications/{connection}",
            post(notifications),
        )
        .route("/channels/teams/bot/{connection}", post(bot_activity))
        .layer(DefaultBodyLimit::max(WEBHOOK_LIMIT))
}

async fn create_meeting(
    State(state): State<AppState>,
    headers: HeaderMap,
    body: Bytes,
) -> ApiResult {
    let (service, connection) = access(&state, &headers)?;
    let request: MeetingRequest = parse(&body)?;
    let created = service.create_meeting(&connection, request).await?;
    Ok((StatusCode::CREATED, Json(created)).into_response())
}

async fn create_chat(State(state): State<AppState>, headers: HeaderMap, body: Bytes) -> ApiResult {
    let (service, connection) = access(&state, &headers)?;
    let request: ChatRequest = parse(&body)?;
    let created = service.create_chat(&connection, request).await?;
    Ok((StatusCode::CREATED, Json(created)).into_response())
}

async fn get_interview(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(id): Path<String>,
) -> ApiResult {
    let (service, connection) = access(&state, &headers)?;
    Ok(Json(service.get(&connection, &id)?).into_response())
}

async fn delete_interview(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(id): Path<String>,
) -> ApiResult {
    let (service, connection) = access(&state, &headers)?;
    service.delete(&connection, &id).await?;
    Ok(StatusCode::NO_CONTENT.into_response())
}

#[derive(Deserialize)]
struct MoveRequest {
    start: DateTime<Utc>,
    end: DateTime<Utc>,
}

async fn move_meeting(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(id): Path<String>,
    body: Bytes,
) -> ApiResult {
    let (service, connection) = access(&state, &headers)?;
    let request: MoveRequest = parse(&body)?;
    let moved = service
        .reschedule(&connection, &id, request.start, request.end)
        .await?;
    Ok(Json(moved).into_response())
}

#[derive(Deserialize, Default)]
struct CancelRequest {
    #[serde(default)]
    comment: String,
}

async fn cancel(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(id): Path<String>,
    body: Bytes,
) -> ApiResult {
    let (service, connection) = access(&state, &headers)?;
    let request: CancelRequest = if body.is_empty() {
        CancelRequest::default()
    } else {
        parse(&body)?
    };
    let cancelled = service.cancel(&connection, &id, &request.comment).await?;
    Ok(Json(cancelled).into_response())
}

#[derive(Deserialize)]
struct ConsentRequest {
    granted: bool,
}

async fn consent(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(id): Path<String>,
    body: Bytes,
) -> ApiResult {
    let (service, connection) = access(&state, &headers)?;
    let request: ConsentRequest = parse(&body)?;
    let updated = service.set_consent(&connection, &id, request.granted, "api")?;
    Ok(Json(updated).into_response())
}

#[derive(Deserialize)]
struct NotifyRequest {
    idempotency_key: String,
    text: String,
}

async fn notify(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(id): Path<String>,
    body: Bytes,
) -> ApiResult {
    let (service, connection) = access(&state, &headers)?;
    let request: NotifyRequest = parse(&body)?;
    let queued = service.notify(&connection, &id, &request.idempotency_key, &request.text)?;
    Ok((
        StatusCode::ACCEPTED,
        Json(json!({"queued": queued, "duplicate": !queued})),
    )
        .into_response())
}

async fn dead_letters(State(state): State<AppState>, headers: HeaderMap) -> ApiResult {
    let (service, connection) = access(&state, &headers)?;
    let jobs = service.dead_letters(&connection)?;
    Ok(Json(json!({"dead_letters": jobs})).into_response())
}

async fn retry_dead_letter(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(id): Path<i64>,
) -> ApiResult {
    let (service, connection) = access(&state, &headers)?;
    service.retry_dead_letter(&connection, id)?;
    Ok(StatusCode::ACCEPTED.into_response())
}

async fn health(State(state): State<AppState>, headers: HeaderMap) -> ApiResult {
    let (service, connection) = access(&state, &headers)?;
    Ok(Json(service.health(&connection)?).into_response())
}

/// Graph change and lifecycle notifications. Work is queued before answering,
/// because Graph expects a reply within three seconds.
async fn notifications(
    State(state): State<AppState>,
    Path(connection): Path<String>,
    Query(query): Query<HashMap<String, String>>,
    body: Bytes,
) -> Response {
    let Some(service) = &state.teams else {
        return StatusCode::NOT_FOUND.into_response();
    };
    if let Some(token) = query.get("validationToken") {
        if token.len() > 2_048 {
            return StatusCode::BAD_REQUEST.into_response();
        }
        return (
            [
                (header::CONTENT_TYPE, "text/plain"),
                (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
            ],
            token.clone(),
        )
            .into_response();
    }
    let Ok(body) = serde_json::from_slice::<Value>(&body) else {
        return StatusCode::BAD_REQUEST.into_response();
    };
    match service.accept_notifications(&connection, &body) {
        // Rejected items look the same as accepted ones to the caller.
        Ok(_) | Err(TeamsError::NotFound) => StatusCode::ACCEPTED.into_response(),
        Err(error) => ApiError::from(error).into_response(),
    }
}

async fn bot_activity(
    State(state): State<AppState>,
    Path(connection): Path<String>,
    headers: HeaderMap,
    body: Bytes,
) -> StatusCode {
    let Some(service) = &state.teams else {
        return StatusCode::NOT_FOUND;
    };
    let Ok(activity) = serde_json::from_slice::<Value>(&body) else {
        return StatusCode::BAD_REQUEST;
    };
    let authorization = headers
        .get(header::AUTHORIZATION)
        .and_then(|value| value.to_str().ok());
    match service
        .accept_activity(&connection, authorization, &activity)
        .await
    {
        Ok(()) => StatusCode::ACCEPTED,
        Err(BotRejection::Unauthorized) => StatusCode::UNAUTHORIZED,
        Err(BotRejection::Unavailable) => StatusCode::SERVICE_UNAVAILABLE,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::{body::Body, http::Request};
    use tower::ServiceExt;
    use voice_runtime::{
        EngineCatalog, MockSpeechEngine, SpeechEngine, SpeechStudio, StudioConfig,
    };

    fn app(teams: bool) -> Router {
        let path = std::env::temp_dir().join(format!("teams-{}.db", uuid::Uuid::new_v4()));
        let config = TeamsConfig::from_lookup(|name| match name {
            "TEAMS_CONNECTIONS" => Some(
                r#"[{"id":"a","tenant_id":"t","client_id":"c","client_secret_env":"S",
                "organizer_user_id":"o","organizer_email":"o@x.test",
                "gateway_api_key_env":"K","ai_service_api_key_env":"S"}]"#
                    .into(),
            ),
            "S" => Some("secret".into()),
            "K" => Some("tenant-key".into()),
            "TEAMS_DB_PATH" => Some(path.to_string_lossy().into_owned()),
            _ => None,
        })
        .unwrap()
        .unwrap();
        let engine: Arc<dyn SpeechEngine> = Arc::new(MockSpeechEngine::default());
        let service = build(config, "http://127.0.0.1:9", None).unwrap();
        crate::ws_handler::router(AppState {
            ai: AiClient::new("http://127.0.0.1:9"),
            // No gateway key: other channels are open here, Teams must not be.
            api_key: None,
            session_config: crate::session::SessionConfig::default(),
            studio: Arc::new(SpeechStudio::new(engine.clone(), StudioConfig::default())),
            engines: Arc::new(EngineCatalog::new("mock").register(engine)),
            managed_call: None,
            calls: None,
            twilio: None,
            scheduler: None,
            calendar: None,
            audit: None,
            teams: teams.then(|| Arc::new(service)),
        })
    }

    async fn call(
        app: Router,
        method: &str,
        path: &str,
        key: Option<&str>,
    ) -> (StatusCode, String) {
        let mut request = Request::builder().method(method).uri(path);
        if let Some(key) = key {
            request = request.header("authorization", format!("Bearer {key}"));
        }
        let response = app
            .oneshot(request.body(Body::from("{}")).unwrap())
            .await
            .unwrap();
        let status = response.status();
        let body = axum::body::to_bytes(response.into_body(), 65_536)
            .await
            .unwrap();
        (status, String::from_utf8_lossy(&body).into_owned())
    }

    #[tokio::test]
    async fn teams_routes_always_need_the_connection_key() {
        let path = "/channels/teams/health";
        for key in [None, Some("wrong"), Some("secret")] {
            let (status, _) = call(app(true), "GET", path, key).await;
            assert_eq!(status, StatusCode::UNAUTHORIZED);
        }
        let (status, body) = call(app(true), "GET", path, Some("tenant-key")).await;
        assert_eq!(status, StatusCode::OK);
        assert!(!body.contains("secret") && !body.contains("tenant-key"));
        let (status, _) = call(app(false), "GET", path, Some("tenant-key")).await;
        assert_eq!(status, StatusCode::SERVICE_UNAVAILABLE);
    }

    #[tokio::test]
    async fn webhooks_echo_validation_and_refuse_unsigned_bot_calls() {
        let path = "/channels/teams/notifications/a?validationToken=ab%20c%2Bd";
        let (status, body) = call(app(true), "POST", path, None).await;
        assert_eq!((status, body.as_str()), (StatusCode::OK, "ab c+d"));
        let (status, _) = call(app(true), "POST", "/channels/teams/bot/a", None).await;
        assert_eq!(status, StatusCode::UNAUTHORIZED);
        let (status, _) = call(app(true), "POST", "/channels/teams/notifications/a", None).await;
        assert_eq!(status, StatusCode::ACCEPTED);
    }
}
