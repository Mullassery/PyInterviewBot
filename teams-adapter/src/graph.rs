//! Microsoft Graph v1.0 with application permissions.
//!
//! Errors carry a status and Microsoft's error code, never a response body,
//! because bodies can hold names and addresses.

use std::sync::Arc;
use std::time::{Duration, Instant};

use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine};
use chrono::{DateTime, SecondsFormat, Utc};
use reqwest::{header, Method, StatusCode};
use serde_json::{json, Value};
use thiserror::Error;
use tokio::sync::Mutex;

use crate::attribution::Person;
use crate::config::Secret;

const ATTEMPTS: u32 = 3;
const MAX_INLINE_WAIT: Duration = Duration::from_secs(5);
const MAX_TRANSCRIPT_BYTES: usize = 20 * 1024 * 1024;
const MAX_PAGES: usize = 20;

#[derive(Debug, Clone, PartialEq, Eq, Error)]
pub enum GraphError {
    #[error("Graph is unavailable ({0})")]
    Transient(String),
    #[error("Graph denied access ({code})")]
    Denied { code: String },
    #[error("Graph resource not found")]
    NotFound,
    #[error("Graph rejected the request ({status} {code})")]
    Rejected { status: u16, code: String },
    #[error("Microsoft sign-in failed ({0})")]
    Auth(String),
    #[error("unexpected Graph response: {0}")]
    Protocol(&'static str),
}

impl GraphError {
    pub fn is_transient(&self) -> bool {
        matches!(self, Self::Transient(_))
    }

    pub fn has_code(&self, wanted: &str) -> bool {
        matches!(self, Self::Denied { code } if code == wanted)
    }
}

fn transport(error: reqwest::Error) -> GraphError {
    GraphError::Transient(
        if error.is_timeout() {
            "timeout"
        } else {
            "network"
        }
        .into(),
    )
}

/// Client-credentials tokens, kept in memory only.
pub struct TokenSource {
    http: reqwest::Client,
    url: String,
    client_id: String,
    secret: Secret,
    scope: &'static str,
    cache: Mutex<Option<(Arc<str>, Instant)>>,
}

impl TokenSource {
    pub fn new(
        http: reqwest::Client,
        login_base: &str,
        tenant: &str,
        client_id: &str,
        secret: Secret,
        scope: &'static str,
    ) -> Self {
        Self {
            http,
            url: format!(
                "{}/{}/oauth2/v2.0/token",
                login_base.trim_end_matches('/'),
                urlencoding::encode(tenant)
            ),
            client_id: client_id.to_string(),
            secret,
            scope,
            cache: Mutex::new(None),
        }
    }

    pub async fn token(&self) -> Result<Arc<str>, GraphError> {
        let mut cache = self.cache.lock().await;
        if let Some((token, expires)) = cache.as_ref() {
            if *expires > Instant::now() {
                return Ok(token.clone());
            }
        }
        let form = serde_urlencoded::to_string([
            ("client_id", self.client_id.as_str()),
            ("client_secret", self.secret.expose()),
            ("scope", self.scope),
            ("grant_type", "client_credentials"),
        ])
        .map_err(|_| GraphError::Protocol("token form"))?;
        let response = self
            .http
            .post(&self.url)
            .header(header::CONTENT_TYPE, "application/x-www-form-urlencoded")
            .body(form)
            .send()
            .await
            .map_err(transport)?;
        let status = response.status();
        if status.is_server_error() || status == StatusCode::TOO_MANY_REQUESTS {
            return Err(GraphError::Transient(status.as_u16().to_string()));
        }
        let body: Value = response.json().await.unwrap_or(Value::Null);
        if !status.is_success() {
            let code = body["error"].as_str().unwrap_or("unknown_error");
            // The AADSTS number says what is wrong; the description can hold names.
            return Err(GraphError::Auth(match body["error_codes"][0].as_u64() {
                Some(number) => format!("{code}, AADSTS{number}"),
                None => code.to_string(),
            }));
        }
        let token: Arc<str> = body["access_token"]
            .as_str()
            .ok_or(GraphError::Protocol("token missing"))?
            .into();
        let lifetime = body["expires_in"].as_u64().unwrap_or(3600);
        let expires = Instant::now() + Duration::from_secs(lifetime.saturating_sub(120));
        *cache = Some((token.clone(), expires));
        Ok(token)
    }

    pub async fn forget(&self) {
        *self.cache.lock().await = None;
    }
}

#[derive(Debug, Clone)]
pub struct NewEvent<'a> {
    /// Graph returns the same event for a repeated ID, so a retry is safe.
    pub transaction_id: &'a str,
    pub subject: &'a str,
    pub body: &'a str,
    pub start: DateTime<Utc>,
    pub end: DateTime<Utc>,
    pub attendees: Vec<&'a Person>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CalendarEvent {
    pub id: String,
    pub join_url: Option<String>,
    pub start: DateTime<Utc>,
    pub end: DateTime<Utc>,
    pub cancelled: bool,
    /// (lowercase email, response)
    pub responses: Vec<(String, String)>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TranscriptInfo {
    pub id: String,
    pub created: Option<DateTime<Utc>>,
    pub ended: Option<DateTime<Utc>>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AttendanceRecord {
    pub name: String,
    pub email: Option<String>,
    pub role: Option<String>,
    pub intervals: Vec<(DateTime<Utc>, DateTime<Utc>)>,
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Attendance {
    pub started: Option<DateTime<Utc>>,
    pub ended: Option<DateTime<Utc>>,
    pub records: Vec<AttendanceRecord>,
}

pub struct GraphClient {
    http: reqwest::Client,
    base: String,
    tokens: TokenSource,
    user: String,
}

fn timestamp(value: &Value) -> Option<DateTime<Utc>> {
    let text = value.as_str()?;
    DateTime::parse_from_rfc3339(text)
        .map(|time| time.with_timezone(&Utc))
        .ok()
        // Calendar times come without an offset; we always ask for UTC.
        .or_else(|| {
            chrono::NaiveDateTime::parse_from_str(text, "%Y-%m-%dT%H:%M:%S%.f")
                .ok()
                .map(|time| time.and_utc())
        })
}

fn graph_time(time: DateTime<Utc>) -> Value {
    json!({"dateTime": time.format("%Y-%m-%dT%H:%M:%S").to_string(), "timeZone": "UTC"})
}

fn error_code(body: &Value) -> String {
    let error = &body["error"];
    if error["message"]
        .as_str()
        .is_some_and(|text| text.contains("No application access policy"))
    {
        return "NoApplicationAccessPolicy".into();
    }
    error["innerError"]["code"]
        .as_str()
        .or_else(|| error["code"].as_str())
        .unwrap_or("unknown")
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || "._-".contains(*c))
        .take(80)
        .collect()
}

/// Field layout follows Rusty Teams' `new_event_body` (MIT, see
/// THIRD_PARTY_NOTICES.md).
fn event_body(event: &NewEvent<'_>) -> Value {
    json!({
        "transactionId": event.transaction_id,
        "subject": event.subject,
        "body": {"contentType": "text", "content": event.body},
        "start": graph_time(event.start),
        "end": graph_time(event.end),
        "attendees": event.attendees.iter().map(|person| json!({
            "type": "required",
            "emailAddress": {"address": person.email, "name": person.name},
        })).collect::<Vec<_>>(),
        "isOnlineMeeting": true,
        "onlineMeetingProvider": "teamsForBusiness",
        "allowNewTimeProposals": false,
    })
}

fn parse_event(body: &Value) -> Result<CalendarEvent, GraphError> {
    let time = |name: &str| {
        timestamp(&body[name]["dateTime"]).ok_or(GraphError::Protocol("event time missing"))
    };
    Ok(CalendarEvent {
        id: body["id"]
            .as_str()
            .ok_or(GraphError::Protocol("event id missing"))?
            .to_string(),
        join_url: body["onlineMeeting"]["joinUrl"]
            .as_str()
            .map(str::to_string),
        start: time("start")?,
        end: time("end")?,
        cancelled: body["isCancelled"].as_bool().unwrap_or(false),
        responses: body["attendees"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|attendee| {
                Some((
                    attendee["emailAddress"]["address"].as_str()?.to_lowercase(),
                    attendee["status"]["response"].as_str()?.to_string(),
                ))
            })
            .collect(),
    })
}

impl GraphClient {
    pub fn new(http: reqwest::Client, base: &str, tokens: TokenSource, user: &str) -> Self {
        Self {
            http,
            base: base.trim_end_matches('/').to_string(),
            tokens,
            user: urlencoding::encode(user).into_owned(),
        }
    }

    fn user_url(&self, path: &str) -> String {
        format!("{}/users/{}{path}", self.base, self.user)
    }

    /// Never sends the token to another host. Adapted from Rusty Teams'
    /// `ensure_graph_url` (MIT, see THIRD_PARTY_NOTICES.md).
    fn ensure_own_url(&self, url: &str) -> Result<(), GraphError> {
        match url.strip_prefix(&self.base) {
            Some(rest) if rest.starts_with('/') => Ok(()),
            _ => Err(GraphError::Protocol("link to another host")),
        }
    }

    /// `repeatable` requests are retried after a server error. Others are retried
    /// only after 429, where Graph did not act on them.
    async fn send(
        &self,
        method: Method,
        url: &str,
        body: Option<&Value>,
        accept: &str,
        repeatable: bool,
    ) -> Result<reqwest::Response, GraphError> {
        self.ensure_own_url(url)?;
        let mut reauthenticated = false;
        let mut attempt = 1;
        loop {
            let token = self.tokens.token().await?;
            let mut request = self
                .http
                .request(method.clone(), url)
                .bearer_auth(&token)
                .header(header::ACCEPT, accept)
                .header("Prefer", "outlook.timezone=\"UTC\"");
            if let Some(body) = body {
                request = request.json(body);
            } else if method == Method::POST {
                request = request.header(header::CONTENT_LENGTH, 0);
            }
            let (reason, wait) = match request.send().await {
                Ok(response) => {
                    let status = response.status();
                    if status.is_success() {
                        return Ok(response);
                    }
                    if status == StatusCode::UNAUTHORIZED && !reauthenticated {
                        reauthenticated = true;
                        self.tokens.forget().await;
                        continue;
                    }
                    let throttled = status == StatusCode::TOO_MANY_REQUESTS;
                    if !throttled && !status.is_server_error() {
                        let body = response.json().await.unwrap_or(Value::Null);
                        let code = error_code(&body);
                        return Err(match status {
                            StatusCode::NOT_FOUND | StatusCode::GONE => GraphError::NotFound,
                            StatusCode::FORBIDDEN | StatusCode::UNAUTHORIZED => {
                                GraphError::Denied { code }
                            }
                            _ => GraphError::Rejected {
                                status: status.as_u16(),
                                code,
                            },
                        });
                    }
                    let wait = response
                        .headers()
                        .get(header::RETRY_AFTER)
                        .and_then(|value| value.to_str().ok())
                        .and_then(|value| value.parse().ok())
                        .map(Duration::from_secs);
                    let error = GraphError::Transient(status.as_u16().to_string());
                    if !repeatable && !throttled {
                        return Err(error);
                    }
                    (error, wait)
                }
                Err(error) if repeatable || error.is_connect() => (transport(error), None),
                Err(error) => return Err(transport(error)),
            };
            let wait = wait.unwrap_or(Duration::from_millis(200 << attempt));
            // A long wait belongs to the job queue, not to this request.
            if attempt >= ATTEMPTS || wait > MAX_INLINE_WAIT {
                return Err(reason);
            }
            attempt += 1;
            tokio::time::sleep(wait).await;
        }
    }

    async fn json(
        &self,
        method: Method,
        url: &str,
        body: Option<&Value>,
        repeatable: bool,
    ) -> Result<Value, GraphError> {
        let response = self
            .send(method, url, body, "application/json", repeatable)
            .await?;
        response
            .json()
            .await
            .map_err(|_| GraphError::Protocol("invalid JSON"))
    }

    async fn all_pages(&self, url: String) -> Result<Vec<Value>, GraphError> {
        let mut items = Vec::new();
        let mut next = Some(url);
        for _ in 0..MAX_PAGES {
            let Some(url) = next.take() else {
                return Ok(items);
            };
            let mut page = self.json(Method::GET, &url, None, true).await?;
            if let Value::Array(values) = page["value"].take() {
                items.extend(values);
            }
            next = page["@odata.nextLink"].as_str().map(str::to_string);
        }
        match next {
            None => Ok(items),
            Some(_) => Err(GraphError::Protocol("too many pages")),
        }
    }

    pub async fn create_event(&self, event: &NewEvent<'_>) -> Result<CalendarEvent, GraphError> {
        let url = self.user_url("/events");
        let body = event_body(event);
        parse_event(&self.json(Method::POST, &url, Some(&body), true).await?)
    }

    /// Application permissions in the current token.
    pub async fn granted_roles(&self) -> Result<Vec<String>, GraphError> {
        let token = self.tokens.token().await?;
        let claims: Value = token
            .split('.')
            .nth(1)
            .and_then(|part| URL_SAFE_NO_PAD.decode(part).ok())
            .and_then(|bytes| serde_json::from_slice(&bytes).ok())
            .ok_or(GraphError::Protocol("unreadable token"))?;
        Ok(claims["roles"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|role| role.as_str().map(str::to_string))
            .collect())
    }

    pub async fn read_calendar(&self) -> Result<(), GraphError> {
        let url = self.user_url("/events?$top=1&$select=id");
        self.json(Method::GET, &url, None, true).await.map(drop)
    }

    /// Removes an event without a message. The service itself cancels instead.
    pub async fn delete_event(&self, event_id: &str) -> Result<(), GraphError> {
        let url = self.event_url(event_id);
        self.send(Method::DELETE, &url, None, "application/json", true)
            .await
            .map(drop)
    }

    fn event_url(&self, event_id: &str) -> String {
        self.user_url(&format!("/events/{}", urlencoding::encode(event_id)))
    }

    pub async fn get_event(&self, event_id: &str) -> Result<CalendarEvent, GraphError> {
        let url = format!(
            "{}?$select=id,start,end,isCancelled,attendees,onlineMeeting",
            self.event_url(event_id)
        );
        parse_event(&self.json(Method::GET, &url, None, true).await?)
    }

    pub async fn move_event(
        &self,
        event_id: &str,
        start: DateTime<Utc>,
        end: DateTime<Utc>,
    ) -> Result<(), GraphError> {
        let body = json!({"start": graph_time(start), "end": graph_time(end)});
        self.json(Method::PATCH, &self.event_url(event_id), Some(&body), true)
            .await
            .map(drop)
    }

    pub async fn cancel_event(&self, event_id: &str, comment: &str) -> Result<(), GraphError> {
        let url = format!("{}/cancel", self.event_url(event_id));
        let body = json!({"comment": comment});
        self.send(Method::POST, &url, Some(&body), "application/json", true)
            .await
            .map(drop)
    }

    pub async fn find_online_meeting(&self, join_url: &str) -> Result<String, GraphError> {
        let filter = format!("JoinWebUrl eq '{}'", join_url.replace('\'', "''"));
        let url = self.user_url(&format!(
            "/onlineMeetings?$filter={}",
            urlencoding::encode(&filter)
        ));
        let body = self.json(Method::GET, &url, None, true).await?;
        body["value"][0]["id"]
            .as_str()
            .map(str::to_string)
            .ok_or(GraphError::NotFound)
    }

    fn meeting_url(&self, meeting_id: &str, path: &str) -> String {
        self.user_url(&format!(
            "/onlineMeetings/{}{path}",
            urlencoding::encode(meeting_id)
        ))
    }

    pub async fn transcripts(&self, meeting_id: &str) -> Result<Vec<TranscriptInfo>, GraphError> {
        let items = self
            .all_pages(self.meeting_url(meeting_id, "/transcripts"))
            .await?;
        Ok(items
            .iter()
            .filter_map(|item| {
                Some(TranscriptInfo {
                    id: item["id"].as_str().filter(|id| !id.is_empty())?.to_string(),
                    created: timestamp(&item["createdDateTime"]),
                    ended: timestamp(&item["endDateTime"]),
                })
            })
            .collect())
    }

    pub async fn transcript_vtt(
        &self,
        meeting_id: &str,
        transcript_id: &str,
    ) -> Result<String, GraphError> {
        let url = self.meeting_url(
            meeting_id,
            &format!(
                "/transcripts/{}/content?$format=text/vtt",
                urlencoding::encode(transcript_id)
            ),
        );
        let mut response = self.send(Method::GET, &url, None, "text/vtt", true).await?;
        let mut bytes = Vec::new();
        while let Some(chunk) = response.chunk().await.map_err(transport)? {
            if bytes.len() + chunk.len() > MAX_TRANSCRIPT_BYTES {
                return Err(GraphError::Protocol("transcript too large"));
            }
            bytes.extend_from_slice(&chunk);
        }
        String::from_utf8(bytes).map_err(|_| GraphError::Protocol("transcript is not UTF-8"))
    }

    /// Every attendance report of the meeting, merged.
    pub async fn attendance(&self, meeting_id: &str) -> Result<Attendance, GraphError> {
        let reports = self
            .all_pages(self.meeting_url(meeting_id, "/attendanceReports"))
            .await?;
        let mut merged = Attendance::default();
        for id in reports.iter().filter_map(|report| report["id"].as_str()) {
            let url = self.meeting_url(
                meeting_id,
                &format!(
                    "/attendanceReports/{}?$expand=attendanceRecords",
                    urlencoding::encode(id)
                ),
            );
            let report = self.json(Method::GET, &url, None, true).await?;
            let started = timestamp(&report["meetingStartDateTime"]);
            let ended = timestamp(&report["meetingEndDateTime"]);
            merged.started = merged.started.into_iter().chain(started).min();
            merged.ended = merged.ended.max(ended);
            for record in report["attendanceRecords"].as_array().into_iter().flatten() {
                merged.records.push(AttendanceRecord {
                    name: record["identity"]["displayName"]
                        .as_str()
                        .unwrap_or_default()
                        .to_string(),
                    email: record["emailAddress"]
                        .as_str()
                        .filter(|email| !email.is_empty())
                        .map(str::to_string),
                    role: record["role"].as_str().map(str::to_string),
                    intervals: record["attendanceIntervals"]
                        .as_array()
                        .into_iter()
                        .flatten()
                        .filter_map(|interval| {
                            Some((
                                timestamp(&interval["joinDateTime"])?,
                                timestamp(&interval["leaveDateTime"])?,
                            ))
                        })
                        .collect(),
                });
            }
        }
        Ok(merged)
    }

    /// Graph cannot deduplicate mail, so only a 429 is retried here.
    pub async fn send_mail(&self, to: &str, subject: &str, text: &str) -> Result<(), GraphError> {
        let body = json!({
            "message": {
                "subject": subject,
                "body": {"contentType": "Text", "content": text},
                "toRecipients": [{"emailAddress": {"address": to}}],
            },
            "saveToSentItems": true,
        });
        self.send(
            Method::POST,
            &self.user_url("/sendMail"),
            Some(&body),
            "application/json",
            false,
        )
        .await
        .map(drop)
    }

    pub fn events_resource(&self) -> String {
        format!("users/{}/events", self.user)
    }

    pub fn transcripts_resource(&self) -> String {
        format!("users/{}/onlineMeetings/getAllTranscripts", self.user)
    }

    pub async fn subscribe(
        &self,
        resource: &str,
        change_type: &str,
        notification_url: &str,
        client_state: &Secret,
        expires: DateTime<Utc>,
    ) -> Result<(String, DateTime<Utc>), GraphError> {
        let body = json!({
            "changeType": change_type,
            "resource": resource,
            "notificationUrl": notification_url,
            "lifecycleNotificationUrl": notification_url,
            "clientState": client_state.expose(),
            "expirationDateTime": expires.to_rfc3339_opts(SecondsFormat::Secs, true),
        });
        let url = format!("{}/subscriptions", self.base);
        let created = self.json(Method::POST, &url, Some(&body), false).await?;
        let id = created["id"]
            .as_str()
            .ok_or(GraphError::Protocol("subscription id missing"))?;
        Ok((
            id.to_string(),
            timestamp(&created["expirationDateTime"]).unwrap_or(expires),
        ))
    }

    fn subscription_url(&self, id: &str) -> String {
        format!("{}/subscriptions/{}", self.base, urlencoding::encode(id))
    }

    pub async fn renew_subscription(
        &self,
        id: &str,
        expires: DateTime<Utc>,
    ) -> Result<(), GraphError> {
        let body =
            json!({"expirationDateTime": expires.to_rfc3339_opts(SecondsFormat::Secs, true)});
        self.json(Method::PATCH, &self.subscription_url(id), Some(&body), true)
            .await
            .map(drop)
    }

    pub async fn unsubscribe(&self, id: &str) -> Result<(), GraphError> {
        self.send(
            Method::DELETE,
            &self.subscription_url(id),
            None,
            "application/json",
            true,
        )
        .await
        .map(drop)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tokens_stay_on_the_graph_host() {
        let http = reqwest::Client::new();
        let tokens = TokenSource::new(http.clone(), "https://l", "t", "c", Secret::new("s"), "x");
        let graph = GraphClient::new(http, "https://graph.microsoft.com/v1.0", tokens, "u@x");
        assert!(graph
            .ensure_own_url("https://graph.microsoft.com/v1.0/users?$skiptoken=1")
            .is_ok());
        for other in [
            "https://graph.microsoft.com/v1.0.evil.test/x",
            "https://evil.test/v1.0/users",
        ] {
            assert!(graph.ensure_own_url(other).is_err(), "{other}");
        }
    }

    #[test]
    fn known_denials_get_stable_codes() {
        let policy = json!({"error": {"code": "Forbidden", "message": "No application access policy found for this app"}});
        assert_eq!(error_code(&policy), "NoApplicationAccessPolicy");
        let disabled = json!({"error": {"code": "Forbidden", "innerError": {"code": "GraphAccessToTranscriptsDisabled"}}});
        assert_eq!(error_code(&disabled), "GraphAccessToTranscriptsDisabled");
    }
}
