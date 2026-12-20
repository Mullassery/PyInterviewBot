//! Bot Framework messages: the supported way to exchange Teams chat with a
//! candidate. Graph app-only chat sending exists for data migration only.

use std::time::{Duration, Instant};

use jsonwebtoken::{decode, decode_header, jwk::JwkSet, Algorithm, DecodingKey, Validation};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use tokio::sync::Mutex;

use crate::config::{is_safe_base_url, BotConfig};
use crate::graph::{GraphError, TokenSource};

const ISSUER: &str = "https://api.botframework.com";
const KEY_LIFETIME: Duration = Duration::from_secs(12 * 60 * 60);
const KEY_REFETCH_WAIT: Duration = Duration::from_secs(60);
const CHANNEL_ID: &str = "msteams";

/// A verified message in a one-to-one chat.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct BotMessage {
    pub activity_id: String,
    pub conversation_id: String,
    pub service_url: String,
    pub user_id: String,
    pub text: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BotRejection {
    Unauthorized,
    /// Keys could not be loaded, so the sender should retry.
    Unavailable,
}

#[derive(Deserialize)]
struct Claims {
    #[serde(alias = "serviceUrl")]
    serviceurl: Option<String>,
}

struct Keys {
    fetched: Instant,
    document: Value,
}

pub struct BotClient {
    http: reqwest::Client,
    config: BotConfig,
    tokens: TokenSource,
    openid_url: String,
    keys: Mutex<Option<Keys>>,
}

/// Removes mention markup. Other text is untouched.
fn plain_text(text: &str) -> String {
    let mut out = String::new();
    let mut rest = text;
    while let Some(open) = rest.find("<at>") {
        out.push_str(&rest[..open]);
        rest = match rest[open..].find("</at>") {
            Some(close) => &rest[open + close + "</at>".len()..],
            None => "",
        };
    }
    out.push_str(rest);
    out.trim().to_string()
}

/// A signing key, if it may sign for the Teams channel.
fn teams_key(document: &Value, kid: &str) -> Option<DecodingKey> {
    let endorsed = document["keys"].as_array()?.iter().any(|key| {
        key["kid"] == kid
            && key["endorsements"]
                .as_array()
                .is_some_and(|list| list.iter().any(|item| item == CHANNEL_ID))
    });
    let set: JwkSet = serde_json::from_value(document.clone()).ok()?;
    DecodingKey::from_jwk(set.find(kid).filter(|_| endorsed)?).ok()
}

impl BotClient {
    pub fn new(
        http: reqwest::Client,
        config: BotConfig,
        tokens: TokenSource,
        openid_url: &str,
    ) -> Self {
        Self {
            http,
            config,
            tokens,
            openid_url: openid_url.to_string(),
            keys: Mutex::new(None),
        }
    }

    async fn load_keys(&self) -> Result<Value, reqwest::Error> {
        let config: Value = self
            .http
            .get(&self.openid_url)
            .send()
            .await?
            .error_for_status()?
            .json()
            .await?;
        let url = config["jwks_uri"].as_str().unwrap_or_default();
        let url = if is_safe_base_url(url) { url } else { "" };
        self.http
            .get(url)
            .send()
            .await?
            .error_for_status()?
            .json()
            .await
    }

    /// Gets a bot token, to prove that the app ID and secret work.
    pub async fn sign_in(&self) -> Result<(), GraphError> {
        self.tokens.token().await.map(drop)
    }

    /// Microsoft's current keys that can sign Teams messages and that we can use.
    pub async fn usable_keys(&self) -> Result<usize, GraphError> {
        let document = self
            .load_keys()
            .await
            .map_err(|_| GraphError::Transient("bot signing keys".into()))?;
        Ok(document["keys"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|key| teams_key(&document, key["kid"].as_str()?))
            .count())
    }

    async fn key(&self, kid: &str) -> Result<DecodingKey, BotRejection> {
        let find = |document: &Value| teams_key(document, kid);
        let mut keys = self.keys.lock().await;
        if let Some(current) = keys.as_ref() {
            if current.fetched.elapsed() < KEY_LIFETIME {
                if let Some(key) = find(&current.document) {
                    return Ok(key);
                }
                // An unknown key ID may be a rotation, but must not let callers
                // make us refetch on every request.
                if current.fetched.elapsed() < KEY_REFETCH_WAIT {
                    return Err(BotRejection::Unauthorized);
                }
            }
        }
        let document = self
            .load_keys()
            .await
            .map_err(|_| BotRejection::Unavailable)?;
        let key = find(&document).ok_or(BotRejection::Unauthorized);
        *keys = Some(Keys {
            fetched: Instant::now(),
            document,
        });
        key
    }

    /// `Ok(None)` is a genuine activity that this adapter does not handle.
    pub async fn verify(
        &self,
        authorization: Option<&str>,
        activity: &Value,
    ) -> Result<Option<BotMessage>, BotRejection> {
        let token = authorization
            .and_then(|value| value.strip_prefix("Bearer "))
            .ok_or(BotRejection::Unauthorized)?;
        let header = decode_header(token).map_err(|_| BotRejection::Unauthorized)?;
        if header.alg != Algorithm::RS256 {
            return Err(BotRejection::Unauthorized);
        }
        let key = self
            .key(header.kid.as_deref().ok_or(BotRejection::Unauthorized)?)
            .await?;
        let mut validation = Validation::new(Algorithm::RS256);
        validation.set_issuer(&[ISSUER]);
        validation.set_audience(&[&self.config.app_id]);
        validation.set_required_spec_claims(&["exp", "iss", "aud"]);
        validation.validate_nbf = true;
        validation.leeway = 300;
        let claims = decode::<Claims>(token, &key, &validation)
            .map_err(|_| BotRejection::Unauthorized)?
            .claims;
        let service_url = activity["serviceUrl"]
            .as_str()
            .filter(|url| claims.serviceurl.as_deref() == Some(*url) && is_safe_base_url(url))
            .ok_or(BotRejection::Unauthorized)?;
        let tenant = activity["channelData"]["tenant"]["id"]
            .as_str()
            .or_else(|| activity["conversation"]["tenantId"].as_str())
            .unwrap_or_default();
        if activity["channelId"] != CHANNEL_ID
            || !self
                .config
                .allowed_tenants
                .iter()
                .any(|allowed| allowed.eq_ignore_ascii_case(tenant))
        {
            return Err(BotRejection::Unauthorized);
        }
        if activity["type"] != "message"
            || activity["conversation"]["conversationType"] != "personal"
        {
            return Ok(None);
        }
        let text = |value: &Value| {
            value
                .as_str()
                .filter(|text| !text.is_empty())
                .map(String::from)
        };
        let message = (|| {
            Some(BotMessage {
                activity_id: text(&activity["id"])?,
                conversation_id: text(&activity["conversation"]["id"])?,
                service_url: service_url.to_string(),
                user_id: text(&activity["from"]["aadObjectId"])
                    .or_else(|| text(&activity["from"]["id"]))?,
                text: plain_text(activity["text"].as_str()?),
            })
        })();
        Ok(message.filter(|message| !message.text.is_empty()))
    }

    pub async fn send(
        &self,
        service_url: &str,
        conversation_id: &str,
        reply_to: Option<&str>,
        text: &str,
    ) -> Result<(), GraphError> {
        let mut url = format!(
            "{}/v3/conversations/{}/activities",
            service_url.trim_end_matches('/'),
            urlencoding::encode(conversation_id)
        );
        if let Some(id) = reply_to {
            url.push('/');
            url.push_str(&urlencoding::encode(id));
        }
        let response = self
            .http
            .post(url)
            .bearer_auth(self.tokens.token().await?)
            .json(&json!({
                "type": "message",
                "textFormat": "plain",
                "text": text,
                "replyToId": reply_to,
            }))
            .send()
            .await
            .map_err(|_| GraphError::Transient("network".into()))?;
        let status = response.status();
        match status.as_u16() {
            200..=299 => Ok(()),
            401 => {
                self.tokens.forget().await;
                Err(GraphError::Transient("401".into()))
            }
            429 | 500..=599 => Err(GraphError::Transient(status.as_u16().to_string())),
            403 => Err(GraphError::Denied {
                code: "BotBlocked".into(),
            }),
            404 => Err(GraphError::NotFound),
            status => Err(GraphError::Rejected {
                status,
                code: "BotConnector".into(),
            }),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mentions_are_removed_from_text() {
        assert_eq!(
            plain_text("<at>Bot</at> I led a < b work "),
            "I led a < b work"
        );
    }
}
