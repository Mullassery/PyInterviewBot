//! Checks a connection against the real tenant, through the same clients the
//! service uses. Run it with `cargo run -p teams-adapter --bin teams-check`.

use std::time::Duration as StdDuration;

use chrono::{DateTime, Duration, DurationRound, Utc};
use uuid::Uuid;

use crate::attribution::Person;
use crate::config::TeamsConfig;
use crate::graph::{GraphClient, GraphError, NewEvent};
use crate::service::{build_links, Link};

/// Mail and calendar access is granted in Exchange and is not in the token.
const ROLES: [&str; 3] = [
    "OnlineMeetings.Read.All",
    "OnlineMeetingTranscript.Read.All",
    "OnlineMeetingArtifact.Read.All",
];
const SUBJECT: &str = "PyInterviewBot connection test (safe to delete)";

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Outcome {
    Passed,
    Failed(String),
    Skipped(String),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Check {
    pub name: &'static str,
    pub outcome: Outcome,
}

#[derive(Debug, Clone, Default)]
pub struct Options {
    /// Book, move and remove a test meeting, and email the organizer.
    pub write: bool,
    /// Also invite this address, so it gets an invitation and a cancellation.
    pub invite: Option<String>,
}

fn hint(error: &GraphError) -> &'static str {
    match error {
        GraphError::Auth(code) if code.ends_with("AADSTS90002") => {
            "Microsoft does not know this tenant_id"
        }
        GraphError::Auth(code) if code.ends_with("AADSTS700016") => {
            "the app ID is wrong or not in this tenant"
        }
        GraphError::Auth(code) if code.ends_with("AADSTS7000215") => {
            "the secret is wrong; use its value, not its ID"
        }
        GraphError::Auth(code) if code.ends_with("AADSTS7000222") => "the secret has expired",
        GraphError::Denied { code } if code == "NoApplicationAccessPolicy" => {
            "run the Teams setup step; a new policy can take 30 minutes"
        }
        GraphError::Denied { code } if code == "GraphAccessToTranscriptsDisabled" => {
            "transcript access through Graph is turned off in this tenant"
        }
        GraphError::Denied { .. } => {
            "a permission is missing; a new one can take up to 2 hours in Exchange"
        }
        GraphError::NotFound => "check organizer_user_id, and that it has a mailbox",
        GraphError::Transient(_) => "try again",
        _ => "see docs/TEAMS.md",
    }
}

#[derive(Default)]
struct Report(Vec<Check>);

impl Report {
    fn add(&mut self, name: &'static str, outcome: Outcome) {
        self.0.push(Check { name, outcome });
    }

    fn result<T>(&mut self, name: &'static str, result: Result<T, GraphError>) -> Option<T> {
        match result {
            Ok(value) => {
                self.add(name, Outcome::Passed);
                Some(value)
            }
            Err(error) => {
                let detail = format!("{error}: {}", hint(&error));
                self.add(name, Outcome::Failed(detail));
                None
            }
        }
    }

    fn expect(&mut self, name: &'static str, ok: bool, problem: &str) {
        self.add(
            name,
            if ok {
                Outcome::Passed
            } else {
                Outcome::Failed(problem.into())
            },
        );
    }
}

/// `wait` is the pause between attempts to find a meeting that was just booked.
pub async fn run(
    config: &TeamsConfig,
    connection: &str,
    options: &Options,
    wait: StdDuration,
) -> Result<Vec<Check>, String> {
    let links = build_links(config)?;
    let link = links
        .get(connection)
        .ok_or_else(|| format!("no Teams connection named '{connection}'"))?;
    let mut report = Report::default();
    bot(link, &mut report).await;
    webhook(config, connection, &mut report).await?;
    let graph = &link.graph;
    if let Some(roles) = report.result("sign in to Microsoft Graph", graph.granted_roles().await) {
        let missing: Vec<_> = ROLES
            .into_iter()
            .filter(|wanted| !roles.iter().any(|role| role == wanted))
            .collect();
        report.expect(
            "meeting permissions granted",
            missing.is_empty(),
            &format!("missing {}", missing.join(", ")),
        );
        let readable = report.result("read the organizer's calendar", graph.read_calendar().await);
        if !options.write {
            report.add(
                "book a real Teams meeting",
                Outcome::Skipped("add --write".into()),
            );
        } else if readable.is_some() {
            meeting(link, options, wait, &mut report).await;
            report.result(
                "email the organizer",
                graph
                    .send_mail(
                        &link.config.organizer.email,
                        SUBJECT,
                        "PyInterviewBot can send reminders from this mailbox.",
                    )
                    .await,
            );
        }
    }
    Ok(report.0)
}

async fn bot(link: &Link, report: &mut Report) {
    let Some(bot) = &link.bot else {
        report.add("bot", Outcome::Skipped("no bot configured".into()));
        return;
    };
    if let Some(count) = report.result("load the bot signing keys", bot.usable_keys().await) {
        report.expect("a key can sign for Teams", count > 0, "no usable key");
    }
    report.result("sign in as the bot", bot.sign_in().await);
}

/// Does what Microsoft does when it validates a webhook address.
async fn webhook(
    config: &TeamsConfig,
    connection: &str,
    report: &mut Report,
) -> Result<(), String> {
    let name = "webhook address reachable";
    let Some(base) = &config.public_base_url else {
        report.add(
            name,
            Outcome::Skipped("TEAMS_PUBLIC_BASE_URL is not set".into()),
        );
        return Ok(());
    };
    let token = Uuid::new_v4().to_string();
    let http = reqwest::Client::builder()
        .timeout(StdDuration::from_secs(10))
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .map_err(|error| error.to_string())?;
    let echoed = async {
        let url =
            format!("{base}/channels/teams/notifications/{connection}?validationToken={token}");
        http.post(url).send().await.ok()?.text().await.ok()
    }
    .await;
    report.expect(
        name,
        echoed.as_deref() == Some(token.as_str()),
        "no answer from the gateway at TEAMS_PUBLIC_BASE_URL; is it running?",
    );
    Ok(())
}

async fn meeting(link: &Link, options: &Options, wait: StdDuration, report: &mut Report) {
    let graph = &link.graph;
    let guest = options.invite.as_ref().map(|email| Person {
        name: None,
        email: email.clone(),
    });
    let start = (Utc::now() + Duration::days(1))
        .duration_trunc(Duration::hours(1))
        .unwrap_or_else(|_| Utc::now() + Duration::days(1));
    let id = Uuid::new_v4().to_string();
    let request = NewEvent {
        transaction_id: &id,
        subject: SUBJECT,
        body: "This meeting tests the connection. It is removed automatically.",
        start,
        end: start + Duration::minutes(30),
        attendees: guest.iter().collect(),
    };
    let Some(event) = report.result("book a test meeting", graph.create_event(&request).await)
    else {
        return;
    };
    let mut booked = vec![event.id.clone()];
    if let Some(again) = report.result("repeat the booking", graph.create_event(&request).await) {
        let same = again.id == event.id;
        if !same {
            booked.push(again.id);
        }
        report.expect(
            "repeating books nothing new",
            same,
            "a second event was made",
        );
    }
    inspect(graph, &event.id, event.join_url, start, wait, report).await;
    for id in booked {
        let removed = if guest.is_some() {
            graph.cancel_event(&id, "Connection test finished.").await
        } else {
            graph.delete_event(&id).await
        };
        if report.result("remove the test meeting", removed).is_none() && guest.is_some() {
            report.result("delete the test meeting", graph.delete_event(&id).await);
        }
    }
}

async fn inspect(
    graph: &GraphClient,
    event_id: &str,
    join_url: Option<String>,
    start: DateTime<Utc>,
    wait: StdDuration,
    report: &mut Report,
) {
    let moved = start + Duration::hours(1);
    let move_result = graph
        .move_event(event_id, moved, moved + Duration::minutes(30))
        .await;
    report.result("move the meeting", move_result);
    let read = report.result("read it back", graph.get_event(event_id).await);
    if let Some(event) = &read {
        report.expect("the new time is stored", event.start == moved, "old time");
    }
    let join_url = join_url.or_else(|| read.and_then(|event| event.join_url));
    report.expect(
        "the meeting has a Teams link",
        join_url.is_some(),
        "no link; does the organizer have a Teams licence?",
    );
    let Some(join_url) = join_url else { return };
    let mut found = graph.find_online_meeting(&join_url).await;
    for _ in 0..4 {
        if found != Err(GraphError::NotFound) {
            break;
        }
        tokio::time::sleep(wait).await;
        found = graph.find_online_meeting(&join_url).await;
    }
    if let Some(id) = report.result("find the Teams meeting", found) {
        report.result("read its transcript list", graph.transcripts(&id).await);
        report.result("read its attendance reports", graph.attendance(&id).await);
    }
}
