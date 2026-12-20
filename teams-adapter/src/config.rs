//! Teams connections. Each one is a tenant with its own app registration, its
//! own gateway key and its own ai-service key, so nothing is shared by default.

use std::collections::HashSet;
use std::fmt;

use serde::Deserialize;
use sha2::{Digest, Sha256};

use crate::attribution::Person;

/// A credential. It has no `Serialize`, and `Debug` hides the value.
#[derive(Clone, PartialEq, Eq)]
pub struct Secret(String);

impl Secret {
    pub fn new(value: impl Into<String>) -> Self {
        Self(value.into())
    }

    pub fn expose(&self) -> &str {
        &self.0
    }

    /// Compares digests, so timing says nothing about the value or its length.
    pub fn matches(&self, supplied: &str) -> bool {
        let expected = Sha256::digest(self.0.as_bytes());
        let supplied = Sha256::digest(supplied.as_bytes());
        expected
            .iter()
            .zip(supplied.iter())
            .fold(0u8, |diff, (a, b)| diff | (a ^ b))
            == 0
    }
}

impl fmt::Debug for Secret {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("[redacted]")
    }
}

#[derive(Debug, Clone)]
pub struct BotConfig {
    pub app_id: String,
    pub app_secret: Secret,
    /// Tenants whose users may message the bot.
    pub allowed_tenants: Vec<String>,
}

#[derive(Debug, Clone)]
pub struct ConnectionConfig {
    pub id: String,
    pub tenant_id: String,
    pub client_id: String,
    pub client_secret: Secret,
    pub organizer: Person,
    /// Object ID or UPN of the mailbox that owns the meetings.
    pub organizer_user_id: String,
    pub gateway_api_key: Secret,
    pub ai_service_api_key: Secret,
    pub bot: Option<BotConfig>,
}

#[derive(Debug, Clone)]
pub struct Endpoints {
    pub graph: String,
    pub login: String,
    pub bot_openid: String,
}

impl Default for Endpoints {
    fn default() -> Self {
        Self {
            graph: "https://graph.microsoft.com/v1.0".into(),
            login: "https://login.microsoftonline.com".into(),
            bot_openid: "https://login.botframework.com/v1/.well-known/openidconfiguration".into(),
        }
    }
}

#[derive(Debug, Clone)]
pub struct TeamsConfig {
    pub connections: Vec<ConnectionConfig>,
    /// Public HTTPS origin for webhooks. Without it the adapter only polls.
    pub public_base_url: Option<String>,
    pub db_path: String,
    pub retention_days: Option<i64>,
    pub endpoints: Endpoints,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RawBot {
    app_id: String,
    app_secret_env: String,
    #[serde(default)]
    allowed_tenants: Vec<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RawConnection {
    id: String,
    tenant_id: String,
    client_id: String,
    client_secret_env: String,
    organizer_user_id: String,
    organizer_email: String,
    organizer_name: Option<String>,
    gateway_api_key_env: String,
    ai_service_api_key_env: String,
    bot: Option<RawBot>,
}

/// Credentials may travel over plain HTTP only to this machine.
pub fn is_safe_base_url(url: &str) -> bool {
    let Ok(url) = reqwest::Url::parse(url) else {
        return false;
    };
    match url.scheme() {
        "https" => true,
        "http" => matches!(url.host_str(), Some("127.0.0.1" | "localhost" | "[::1]")),
        _ => false,
    }
}

impl TeamsConfig {
    /// `Ok(None)` when Teams is not configured. A bad configuration is an error,
    /// so the adapter stays off instead of running with part of it.
    pub fn from_env() -> Result<Option<Self>, String> {
        Self::from_lookup(|name| std::env::var(name).ok().filter(|value| !value.is_empty()))
    }

    pub fn from_lookup(lookup: impl Fn(&str) -> Option<String>) -> Result<Option<Self>, String> {
        let raw = match (
            lookup("TEAMS_CONNECTIONS"),
            lookup("TEAMS_CONNECTIONS_FILE"),
        ) {
            (Some(raw), _) => raw,
            (None, Some(path)) => std::fs::read_to_string(&path)
                .map_err(|error| format!("cannot read TEAMS_CONNECTIONS_FILE: {error}"))?,
            (None, None) => return Ok(None),
        };
        let raw: Vec<RawConnection> = serde_json::from_str(&raw)
            .map_err(|error| format!("invalid Teams connections: {error}"))?;
        let secret = |id: &str, name: &str| {
            lookup(name)
                .map(Secret::new)
                .ok_or_else(|| format!("Teams connection '{id}' needs {name}"))
        };
        let mut connections = Vec::new();
        for item in raw {
            if item.id.is_empty()
                || !item
                    .id
                    .chars()
                    .all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_')
            {
                return Err("a Teams connection id may use letters, digits, - and _".into());
            }
            if ["common", "organizations", "consumers"].contains(&item.tenant_id.as_str()) {
                return Err(format!(
                    "Teams connection '{}' needs a specific tenant_id",
                    item.id
                ));
            }
            let bot = match item.bot {
                Some(bot) => Some(BotConfig {
                    app_secret: secret(&item.id, &bot.app_secret_env)?,
                    app_id: bot.app_id,
                    allowed_tenants: if bot.allowed_tenants.is_empty() {
                        vec![item.tenant_id.clone()]
                    } else {
                        bot.allowed_tenants
                    },
                }),
                None => None,
            };
            connections.push(ConnectionConfig {
                client_secret: secret(&item.id, &item.client_secret_env)?,
                gateway_api_key: secret(&item.id, &item.gateway_api_key_env)?,
                ai_service_api_key: secret(&item.id, &item.ai_service_api_key_env)?,
                id: item.id,
                tenant_id: item.tenant_id,
                client_id: item.client_id,
                organizer: Person {
                    name: item.organizer_name,
                    email: item.organizer_email,
                },
                organizer_user_id: item.organizer_user_id,
                bot,
            });
        }
        if connections.is_empty() {
            return Ok(None);
        }
        let mut ids = HashSet::new();
        let mut keys = HashSet::new();
        for connection in &connections {
            if !ids.insert(connection.id.clone()) {
                return Err(format!("duplicate Teams connection '{}'", connection.id));
            }
            if !keys.insert(connection.gateway_api_key.expose().to_string()) {
                return Err("each Teams connection needs its own gateway API key".into());
            }
        }
        let defaults = Endpoints::default();
        let endpoints = Endpoints {
            graph: lookup("TEAMS_GRAPH_BASE_URL").unwrap_or(defaults.graph),
            login: lookup("TEAMS_LOGIN_BASE_URL").unwrap_or(defaults.login),
            bot_openid: lookup("TEAMS_BOT_OPENID_URL").unwrap_or(defaults.bot_openid),
        };
        for url in [&endpoints.graph, &endpoints.login, &endpoints.bot_openid] {
            if !is_safe_base_url(url) {
                return Err(format!("Teams endpoint must use https: {url}"));
            }
        }
        let public_base_url =
            lookup("TEAMS_PUBLIC_BASE_URL").map(|url| url.trim_end_matches('/').to_string());
        if public_base_url
            .as_deref()
            .is_some_and(|url| !url.starts_with("https://"))
        {
            return Err("TEAMS_PUBLIC_BASE_URL must use https".into());
        }
        let retention_days = match lookup("TEAMS_RETENTION_DAYS") {
            Some(raw) => Some(
                raw.parse::<i64>()
                    .ok()
                    .filter(|days| *days > 0)
                    .ok_or("TEAMS_RETENTION_DAYS must be a positive number")?,
            ),
            None => None,
        };
        Ok(Some(Self {
            connections,
            public_base_url,
            db_path: lookup("TEAMS_DB_PATH").unwrap_or_else(|| "data/teams.db".into()),
            retention_days,
            endpoints,
        }))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn connection(id: &str, key_env: &str) -> String {
        format!(
            r#"{{"id":"{id}","tenant_id":"t","client_id":"c","client_secret_env":"S","organizer_user_id":"o","organizer_email":"o@x.test","gateway_api_key_env":"{key_env}","ai_service_api_key_env":"A"}}"#
        )
    }

    fn load(json: String) -> Result<Option<TeamsConfig>, String> {
        TeamsConfig::from_lookup(move |name| match name {
            "TEAMS_CONNECTIONS" => Some(json.clone()),
            "S" => Some("client-secret".into()),
            "A" => Some("ai".into()),
            "K1" | "SAME" => Some("one".into()),
            "K2" => Some("two".into()),
            _ => None,
        })
    }

    #[test]
    fn missing_secrets_and_shared_keys_fail_closed() {
        assert!(TeamsConfig::from_lookup(|_| None).unwrap().is_none());
        assert!(load(format!("[{}]", connection("a", "MISSING"))).is_err());
        let shared = format!("[{},{}]", connection("a", "K1"), connection("b", "SAME"));
        assert!(load(shared).is_err());
        let separate = format!("[{},{}]", connection("a", "K1"), connection("b", "K2"));
        assert_eq!(load(separate).unwrap().unwrap().connections.len(), 2);
    }

    #[test]
    fn secrets_do_not_print() {
        let config = load(format!("[{}]", connection("a", "K1"))).unwrap();
        assert!(!format!("{config:?}").contains("client-secret"));
        assert!(Secret::new("x").matches("x"));
        assert!(!Secret::new("x").matches("xy"));
    }

    #[test]
    fn plain_http_is_for_loopback_only() {
        assert!(is_safe_base_url("http://127.0.0.1:9/v1.0"));
        assert!(!is_safe_base_url("http://graph.microsoft.com/v1.0"));
    }
}
