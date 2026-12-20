//! Teams-only state: which meeting belongs to which interview, the job queue,
//! subscriptions and bot conversations.
//!
//! Interview sessions, transcripts and evidence stay in ai-service. Every lookup
//! takes a connection ID, so one tenant's IDs mean nothing to another.

use std::path::Path;
use std::sync::{Mutex, MutexGuard};

use chrono::{DateTime, Duration, TimeZone, Utc};
use rusqlite::{params, Connection, OptionalExtension, Row};
use serde::Serialize;
use serde_json::Value;
use sha2::{Digest, Sha256};
use uuid::Uuid;

use crate::attribution::Person;
use crate::config::Secret;

pub type StoreResult<T> = Result<T, rusqlite::Error>;

const LEASE_MINUTES: i64 = 10;
const MAX_FAILURES: i64 = 8;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Kind {
    Meeting,
    Chat,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Status {
    Scheduling,
    Scheduled,
    InProgress,
    Ended,
    Transcribed,
    Completed,
    Cancelled,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Consent {
    Pending,
    Granted,
    Declined,
}

macro_rules! text_enum {
    ($name:ident { $($variant:ident = $text:literal),+ $(,)? }) => {
        impl $name {
            pub fn as_str(self) -> &'static str {
                match self { $(Self::$variant => $text),+ }
            }
            fn parse(text: &str) -> rusqlite::Result<Self> {
                match text {
                    $($text => Ok(Self::$variant),)+
                    _ => Err(rusqlite::Error::InvalidQuery),
                }
            }
        }
    };
}
text_enum!(Kind { Meeting = "meeting", Chat = "chat" });
text_enum!(Status {
    Scheduling = "scheduling",
    Scheduled = "scheduled",
    InProgress = "in_progress",
    Ended = "ended",
    Transcribed = "transcribed",
    Completed = "completed",
    Cancelled = "cancelled",
});
text_enum!(Consent {
    Pending = "pending",
    Granted = "granted",
    Declined = "declined",
});

#[derive(Debug, Clone, Serialize)]
pub struct Interview {
    pub id: String,
    #[serde(skip)]
    pub connection_id: String,
    pub external_id: String,
    pub kind: Kind,
    pub status: Status,
    pub consent: Consent,
    pub subject: String,
    pub start: DateTime<Utc>,
    pub end: DateTime<Utc>,
    #[serde(skip)]
    pub candidate: Person,
    #[serde(skip)]
    pub interviewers: Vec<Person>,
    pub session_id: Option<String>,
    pub event_id: Option<String>,
    pub online_meeting_id: Option<String>,
    pub join_url: Option<String>,
    pub candidate_response: Option<String>,
    pub reminder_offsets_minutes: Vec<i64>,
    #[serde(skip)]
    pub template_id: Option<String>,
    #[serde(skip)]
    pub workflow_id: Option<String>,
}

impl Interview {
    pub fn is_open(&self) -> bool {
        !matches!(self.status, Status::Cancelled | Status::Completed)
    }
}

#[derive(Debug, Clone, Serialize)]
pub struct Participation {
    pub name: String,
    pub role: Option<String>,
    pub joined: DateTime<Utc>,
    pub left: DateTime<Utc>,
}

#[derive(Debug, Clone, Serialize)]
pub struct Job {
    pub id: i64,
    #[serde(skip)]
    pub connection_id: String,
    pub interview_id: Option<String>,
    pub kind: String,
    #[serde(skip)]
    pub payload: Value,
    pub failures: i64,
    #[serde(skip)]
    pub polls: i64,
    pub last_error: Option<String>,
}

pub struct NewJob<'a> {
    pub connection_id: &'a str,
    pub interview_id: Option<&'a str>,
    pub kind: &'a str,
    /// A key is accepted once per connection. Duplicate deliveries are dropped.
    pub key: String,
    /// Jobs in one lane run one at a time, in order.
    pub lane: String,
    pub payload: Value,
    pub run_at: DateTime<Utc>,
}

#[derive(Debug, Clone)]
pub struct Subscription {
    pub kind: String,
    pub connection_id: String,
    pub graph_id: Option<String>,
    pub client_state: Secret,
    pub expires: Option<DateTime<Utc>>,
    pub next_attempt: DateTime<Utc>,
    pub last_error: Option<String>,
}

#[derive(Debug, Clone)]
pub struct Conversation {
    pub interview_id: String,
    pub conversation_id: String,
    pub service_url: String,
    pub user_id: String,
}

pub struct TeamsStore {
    db: Mutex<Connection>,
}

const SCHEMA: &str = "
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS interviews (
  id TEXT PRIMARY KEY,
  connection_id TEXT NOT NULL,
  external_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  status TEXT NOT NULL,
  consent TEXT NOT NULL,
  subject TEXT NOT NULL,
  start_ms INTEGER NOT NULL,
  end_ms INTEGER NOT NULL,
  candidate_name TEXT,
  candidate_email TEXT NOT NULL,
  interviewers TEXT NOT NULL,
  session_id TEXT,
  event_id TEXT,
  online_meeting_id TEXT,
  join_url TEXT,
  candidate_response TEXT,
  reminder_offsets TEXT NOT NULL,
  template_id TEXT,
  workflow_id TEXT,
  link_code_hash TEXT,
  UNIQUE (connection_id, external_id),
  UNIQUE (connection_id, event_id),
  UNIQUE (connection_id, online_meeting_id)
);
CREATE TABLE IF NOT EXISTS participations (
  interview_id TEXT NOT NULL REFERENCES interviews(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  role TEXT,
  joined_ms INTEGER NOT NULL,
  left_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS conversations (
  connection_id TEXT NOT NULL,
  conversation_id TEXT NOT NULL,
  interview_id TEXT NOT NULL UNIQUE REFERENCES interviews(id) ON DELETE CASCADE,
  service_url TEXT NOT NULL,
  user_id TEXT NOT NULL,
  PRIMARY KEY (connection_id, conversation_id)
);
CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  connection_id TEXT NOT NULL,
  interview_id TEXT REFERENCES interviews(id) ON DELETE CASCADE,
  kind TEXT NOT NULL,
  key TEXT NOT NULL,
  lane TEXT NOT NULL,
  payload TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  failures INTEGER NOT NULL DEFAULT 0,
  polls INTEGER NOT NULL DEFAULT 0,
  run_at INTEGER NOT NULL,
  lease_until INTEGER,
  last_error TEXT,
  finished_ms INTEGER,
  UNIQUE (connection_id, key)
);
CREATE INDEX IF NOT EXISTS idx_jobs_due ON jobs(status, run_at);
CREATE INDEX IF NOT EXISTS idx_jobs_lane ON jobs(connection_id, lane, status);
CREATE TABLE IF NOT EXISTS subscriptions (
  connection_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  graph_id TEXT,
  client_state TEXT NOT NULL,
  expires_ms INTEGER,
  next_attempt_ms INTEGER NOT NULL,
  last_error TEXT,
  PRIMARY KEY (connection_id, kind)
);
";

const INTERVIEW: &str = "SELECT id, connection_id, external_id, kind, status, consent, subject,
  start_ms, end_ms, candidate_name, candidate_email, interviewers, session_id, event_id,
  online_meeting_id, join_url, candidate_response, reminder_offsets, template_id, workflow_id
  FROM interviews";

fn time(ms: i64) -> DateTime<Utc> {
    Utc.timestamp_millis_opt(ms).single().unwrap_or_default()
}

fn interview(row: &Row<'_>) -> StoreResult<Interview> {
    let people: Vec<(Option<String>, String)> =
        serde_json::from_str(&row.get::<_, String>(11)?).unwrap_or_default();
    Ok(Interview {
        id: row.get(0)?,
        connection_id: row.get(1)?,
        external_id: row.get(2)?,
        kind: Kind::parse(&row.get::<_, String>(3)?)?,
        status: Status::parse(&row.get::<_, String>(4)?)?,
        consent: Consent::parse(&row.get::<_, String>(5)?)?,
        subject: row.get(6)?,
        start: time(row.get(7)?),
        end: time(row.get(8)?),
        candidate: Person {
            name: row.get(9)?,
            email: row.get(10)?,
        },
        interviewers: people
            .into_iter()
            .map(|(name, email)| Person { name, email })
            .collect(),
        session_id: row.get(12)?,
        event_id: row.get(13)?,
        online_meeting_id: row.get(14)?,
        join_url: row.get(15)?,
        candidate_response: row.get(16)?,
        reminder_offsets_minutes: serde_json::from_str(&row.get::<_, String>(17)?)
            .unwrap_or_default(),
        template_id: row.get(18)?,
        workflow_id: row.get(19)?,
    })
}

const JOB: &str =
    "SELECT id, connection_id, interview_id, kind, payload, failures, polls, last_error FROM jobs";

fn job(row: &Row<'_>) -> StoreResult<Job> {
    Ok(Job {
        id: row.get(0)?,
        connection_id: row.get(1)?,
        interview_id: row.get(2)?,
        kind: row.get(3)?,
        payload: serde_json::from_str(&row.get::<_, String>(4)?).unwrap_or(Value::Null),
        failures: row.get(5)?,
        polls: row.get(6)?,
        last_error: row.get(7)?,
    })
}

fn hash(text: &str) -> String {
    Sha256::digest(text.as_bytes())
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

impl TeamsStore {
    pub fn open(path: impl AsRef<Path>) -> Result<Self, String> {
        let path = path.as_ref();
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent).map_err(|error| error.to_string())?;
        }
        Self::init(Connection::open(path).map_err(|error| error.to_string())?)
    }

    pub fn in_memory() -> Result<Self, String> {
        Self::init(Connection::open_in_memory().map_err(|error| error.to_string())?)
    }

    fn init(db: Connection) -> Result<Self, String> {
        db.execute_batch("PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000;")
            .and_then(|()| db.execute_batch(SCHEMA))
            .map_err(|error| error.to_string())?;
        Ok(Self { db: Mutex::new(db) })
    }

    fn db(&self) -> MutexGuard<'_, Connection> {
        self.db.lock().unwrap_or_else(|poison| poison.into_inner())
    }

    /// Returns false when the external ID is already taken in this connection.
    pub fn insert(&self, item: &Interview, link_code: Option<&str>) -> StoreResult<bool> {
        let people: Vec<_> = item
            .interviewers
            .iter()
            .map(|person| (&person.name, &person.email))
            .collect();
        let changed = self.db().execute(
            "INSERT OR IGNORE INTO interviews (id, connection_id, external_id, kind, status,
               consent, subject, start_ms, end_ms, candidate_name, candidate_email, interviewers,
               reminder_offsets, template_id, workflow_id, link_code_hash)
             VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11,?12,?13,?14,?15,?16)",
            params![
                item.id,
                item.connection_id,
                item.external_id,
                item.kind.as_str(),
                item.status.as_str(),
                item.consent.as_str(),
                item.subject,
                item.start.timestamp_millis(),
                item.end.timestamp_millis(),
                item.candidate.name,
                item.candidate.email,
                serde_json::to_string(&people).unwrap_or_default(),
                serde_json::to_string(&item.reminder_offsets_minutes).unwrap_or_default(),
                item.template_id,
                item.workflow_id,
                link_code.map(hash),
            ],
        )?;
        Ok(changed > 0)
    }

    fn find(&self, connection: &str, column: &str, value: &str) -> StoreResult<Option<Interview>> {
        self.db()
            .query_row(
                &format!("{INTERVIEW} WHERE connection_id=?1 AND {column}=?2"),
                params![connection, value],
                interview,
            )
            .optional()
    }

    pub fn get(&self, connection: &str, id: &str) -> StoreResult<Option<Interview>> {
        self.find(connection, "id", id)
    }

    pub fn by_external_id(&self, connection: &str, id: &str) -> StoreResult<Option<Interview>> {
        self.find(connection, "external_id", id)
    }

    pub fn by_event(&self, connection: &str, id: &str) -> StoreResult<Option<Interview>> {
        self.find(connection, "event_id", id)
    }

    pub fn by_online_meeting(&self, connection: &str, id: &str) -> StoreResult<Option<Interview>> {
        self.find(connection, "online_meeting_id", id)
    }

    pub fn by_link_code(&self, connection: &str, code: &str) -> StoreResult<Option<Interview>> {
        self.find(connection, "link_code_hash", &hash(code))
    }

    pub fn set_link_code(&self, id: &str, code: &str) -> StoreResult<()> {
        self.set(id, "link_code_hash", &hash(code))
    }

    pub fn open_interviews(&self, connection: &str) -> StoreResult<Vec<Interview>> {
        let db = self.db();
        let mut statement = db.prepare(&format!(
            "{INTERVIEW} WHERE connection_id=?1 AND kind='meeting'
             AND status IN ('scheduled','in_progress','ended')"
        ))?;
        let rows = statement.query_map(params![connection], interview)?;
        rows.collect()
    }

    fn set(&self, id: &str, column: &str, value: &str) -> StoreResult<()> {
        self.db().execute(
            &format!("UPDATE interviews SET {column}=?1 WHERE id=?2"),
            params![value, id],
        )?;
        Ok(())
    }

    pub fn set_session(&self, id: &str, session: &str) -> StoreResult<()> {
        self.set(id, "session_id", session)
    }

    pub fn clear_session(&self, id: &str) -> StoreResult<()> {
        self.db().execute(
            "UPDATE interviews SET session_id=NULL WHERE id=?1",
            params![id],
        )?;
        Ok(())
    }

    pub fn set_online_meeting(&self, id: &str, meeting: &str) -> StoreResult<()> {
        self.set(id, "online_meeting_id", meeting)
    }

    pub fn set_candidate_response(&self, id: &str, response: &str) -> StoreResult<()> {
        self.set(id, "candidate_response", response)
    }

    pub fn set_consent(&self, id: &str, consent: Consent) -> StoreResult<()> {
        self.set(id, "consent", consent.as_str())
    }

    /// A cancelled interview stays cancelled, whatever arrives later.
    pub fn set_status(&self, id: &str, status: Status) -> StoreResult<()> {
        self.db().execute(
            "UPDATE interviews SET status=?1 WHERE id=?2 AND status != 'cancelled'",
            params![status.as_str(), id],
        )?;
        Ok(())
    }

    /// Moves a live meeting forward, never back from a transcript.
    pub fn advance(&self, id: &str, status: Status) -> StoreResult<()> {
        self.db().execute(
            "UPDATE interviews SET status=?1 WHERE id=?2
             AND status IN ('scheduled','in_progress','ended')",
            params![status.as_str(), id],
        )?;
        Ok(())
    }

    pub fn set_event(&self, id: &str, event: &str, join_url: Option<&str>) -> StoreResult<()> {
        self.db().execute(
            "UPDATE interviews SET event_id=?1, join_url=?2, status='scheduled'
             WHERE id=?3 AND status='scheduling'",
            params![event, join_url, id],
        )?;
        Ok(())
    }

    pub fn set_times(&self, id: &str, start: DateTime<Utc>, end: DateTime<Utc>) -> StoreResult<()> {
        self.db().execute(
            "UPDATE interviews SET start_ms=?1, end_ms=?2 WHERE id=?3",
            params![start.timestamp_millis(), end.timestamp_millis(), id],
        )?;
        Ok(())
    }

    pub fn replace_participations(&self, id: &str, items: &[Participation]) -> StoreResult<()> {
        let mut db = self.db();
        let tx = db.transaction()?;
        tx.execute(
            "DELETE FROM participations WHERE interview_id=?1",
            params![id],
        )?;
        for item in items {
            tx.execute(
                "INSERT INTO participations VALUES (?1,?2,?3,?4,?5)",
                params![
                    id,
                    item.name,
                    item.role,
                    item.joined.timestamp_millis(),
                    item.left.timestamp_millis()
                ],
            )?;
        }
        tx.commit()
    }

    pub fn participations(&self, id: &str) -> StoreResult<Vec<Participation>> {
        let db = self.db();
        let mut statement = db.prepare(
            "SELECT name, role, joined_ms, left_ms FROM participations
             WHERE interview_id=?1 ORDER BY joined_ms",
        )?;
        let rows = statement.query_map(params![id], |row| {
            Ok(Participation {
                name: row.get(0)?,
                role: row.get(1)?,
                joined: time(row.get(2)?),
                left: time(row.get(3)?),
            })
        })?;
        rows.collect()
    }

    pub fn delete(&self, connection: &str, id: &str) -> StoreResult<bool> {
        let mut db = self.db();
        let tx = db.transaction()?;
        tx.execute(
            "DELETE FROM subscriptions WHERE connection_id=?1 AND kind=?2",
            params![connection, format!("call:{id}")],
        )?;
        let deleted = tx.execute(
            "DELETE FROM interviews WHERE connection_id=?1 AND id=?2",
            params![connection, id],
        )?;
        tx.commit()?;
        Ok(deleted > 0)
    }

    pub fn purge_before(&self, cutoff: DateTime<Utc>) -> StoreResult<usize> {
        let cutoff = cutoff.timestamp_millis();
        let db = self.db();
        db.execute(
            "DELETE FROM jobs WHERE interview_id IS NULL AND finished_ms < ?1",
            params![cutoff],
        )?;
        db.execute("DELETE FROM interviews WHERE end_ms < ?1", params![cutoff])
    }

    /// One conversation per interview and one interview per conversation.
    pub fn bind(&self, connection: &str, item: &Conversation) -> StoreResult<bool> {
        Ok(self.db().execute(
            "INSERT OR IGNORE INTO conversations
             (connection_id, conversation_id, interview_id, service_url, user_id)
             VALUES (?1,?2,?3,?4,?5)",
            params![
                connection,
                item.conversation_id,
                item.interview_id,
                item.service_url,
                item.user_id
            ],
        )? > 0)
    }

    fn conversation_by(
        &self,
        connection: &str,
        column: &str,
        value: &str,
    ) -> StoreResult<Option<Conversation>> {
        self.db()
            .query_row(
                &format!(
                    "SELECT interview_id, conversation_id, service_url, user_id
                     FROM conversations WHERE connection_id=?1 AND {column}=?2"
                ),
                params![connection, value],
                |row| {
                    Ok(Conversation {
                        interview_id: row.get(0)?,
                        conversation_id: row.get(1)?,
                        service_url: row.get(2)?,
                        user_id: row.get(3)?,
                    })
                },
            )
            .optional()
    }

    pub fn conversation(&self, connection: &str, id: &str) -> StoreResult<Option<Conversation>> {
        self.conversation_by(connection, "conversation_id", id)
    }

    pub fn conversation_for(
        &self,
        connection: &str,
        id: &str,
    ) -> StoreResult<Option<Conversation>> {
        self.conversation_by(connection, "interview_id", id)
    }

    /// Releases a finished chat so the same person can link another interview.
    pub fn unbind(&self, connection: &str, conversation: &str) -> StoreResult<()> {
        self.db().execute(
            "DELETE FROM conversations WHERE connection_id=?1 AND conversation_id=?2",
            params![connection, conversation],
        )?;
        Ok(())
    }

    pub fn enqueue(&self, item: &NewJob<'_>) -> StoreResult<bool> {
        Ok(self.db().execute(
            "INSERT OR IGNORE INTO jobs
             (connection_id, interview_id, kind, key, lane, payload, run_at)
             VALUES (?1,?2,?3,?4,?5,?6,?7)",
            params![
                item.connection_id,
                item.interview_id,
                item.kind,
                item.key,
                item.lane,
                item.payload.to_string(),
                item.run_at.timestamp_millis()
            ],
        )? > 0)
    }

    /// Runs the same key again, whatever state it is in. Used when the outcome
    /// may differ now: a later end time, or consent that arrived.
    pub fn reschedule(&self, item: &NewJob<'_>) -> StoreResult<()> {
        if self.enqueue(item)? {
            return Ok(());
        }
        self.db().execute(
            "UPDATE jobs SET status='pending', failures=0, polls=0, run_at=?1, payload=?2,
               finished_ms=NULL
             WHERE connection_id=?3 AND key=?4 AND status != 'running'",
            params![
                item.run_at.timestamp_millis(),
                item.payload.to_string(),
                item.connection_id,
                item.key
            ],
        )?;
        Ok(())
    }

    pub fn claim(&self, now: DateTime<Utc>, limit: usize) -> StoreResult<Vec<Job>> {
        let mut db = self.db();
        let tx = db.transaction()?;
        let now_ms = now.timestamp_millis();
        // A worker died mid-job. Count it, so a job that kills workers ends too.
        tx.execute(
            "UPDATE jobs SET status=CASE WHEN failures+1 >= ?2 THEN 'dead' ELSE 'pending' END,
               failures=failures+1, last_error='worker lost', lease_until=NULL
             WHERE status='running' AND lease_until < ?1",
            params![now_ms, MAX_FAILURES],
        )?;
        let jobs = {
            let mut statement = tx.prepare(&format!(
                "{JOB} WHERE status='pending' AND run_at <= ?1 AND NOT EXISTS (
                   SELECT 1 FROM jobs earlier
                   WHERE earlier.connection_id=jobs.connection_id AND earlier.lane=jobs.lane
                     AND (earlier.status='running'
                          OR (earlier.status='pending' AND earlier.run_at <= ?1
                              AND earlier.id < jobs.id)
                          OR (earlier.status='pending' AND earlier.kind='bot_message'
                              AND earlier.id < jobs.id)))
                 ORDER BY run_at, id LIMIT ?2"
            ))?;
            let rows = statement.query_map(params![now_ms, limit as i64], job)?;
            rows.collect::<StoreResult<Vec<_>>>()?
        };
        let lease = (now + Duration::minutes(LEASE_MINUTES)).timestamp_millis();
        for item in &jobs {
            tx.execute(
                "UPDATE jobs SET status='running', lease_until=?1 WHERE id=?2",
                params![lease, item.id],
            )?;
        }
        tx.commit()?;
        Ok(jobs)
    }

    /// Finished jobs keep their key for deduplication but drop their payload,
    /// which can hold a candidate's message.
    pub fn finish(&self, id: i64) -> StoreResult<()> {
        self.db().execute(
            "UPDATE jobs SET status='done', payload='null', lease_until=NULL, last_error=NULL,
               finished_ms=?1 WHERE id=?2",
            params![Utc::now().timestamp_millis(), id],
        )?;
        Ok(())
    }

    pub fn poll_later(&self, id: i64, run_at: DateTime<Utc>, reason: &str) -> StoreResult<()> {
        self.db().execute(
            "UPDATE jobs SET status='pending', polls=polls+1, run_at=?1, last_error=?2,
               lease_until=NULL WHERE id=?3",
            params![run_at.timestamp_millis(), reason, id],
        )?;
        Ok(())
    }

    /// Returns true when the job is now a dead letter.
    pub fn fail(
        &self,
        item: &Job,
        error: &str,
        permanent: bool,
        now: DateTime<Utc>,
    ) -> StoreResult<bool> {
        let failures = item.failures + 1;
        let dead = permanent || failures >= MAX_FAILURES;
        let wait = Duration::seconds((15i64 << failures.min(8)).min(3600));
        self.db().execute(
            "UPDATE jobs SET status=?1, failures=?2, last_error=?3, run_at=?4, lease_until=NULL,
               finished_ms=?5 WHERE id=?6",
            params![
                if dead { "dead" } else { "pending" },
                failures,
                error,
                (now + wait).timestamp_millis(),
                dead.then(|| now.timestamp_millis()),
                item.id
            ],
        )?;
        Ok(dead)
    }

    pub fn dead_letters(&self, connection: &str) -> StoreResult<Vec<Job>> {
        let db = self.db();
        let mut statement = db.prepare(&format!(
            "{JOB} WHERE connection_id=?1 AND status='dead' ORDER BY id DESC LIMIT 200"
        ))?;
        let rows = statement.query_map(params![connection], job)?;
        rows.collect()
    }

    pub fn retry_dead(&self, connection: &str, id: i64) -> StoreResult<bool> {
        Ok(self.db().execute(
            "UPDATE jobs SET status='pending', failures=0, polls=0, run_at=?1, finished_ms=NULL
             WHERE connection_id=?2 AND id=?3 AND status='dead'",
            params![Utc::now().timestamp_millis(), connection, id],
        )? > 0)
    }

    pub fn cancel_jobs(&self, interview_id: &str) -> StoreResult<()> {
        self.db().execute(
            "UPDATE jobs SET status='cancelled', payload='null', finished_ms=?1
             WHERE interview_id=?2 AND status IN ('pending','dead')",
            params![Utc::now().timestamp_millis(), interview_id],
        )?;
        Ok(())
    }

    pub fn job_counts(&self, connection: &str) -> StoreResult<Vec<(String, i64)>> {
        let db = self.db();
        let mut statement =
            db.prepare("SELECT status, COUNT(*) FROM jobs WHERE connection_id=?1 GROUP BY status")?;
        let rows =
            statement.query_map(params![connection], |row| Ok((row.get(0)?, row.get(1)?)))?;
        rows.collect()
    }

    pub fn oldest_due(&self, connection: &str) -> StoreResult<Option<DateTime<Utc>>> {
        let oldest: Option<i64> = self.db().query_row(
            "SELECT MIN(run_at) FROM jobs WHERE connection_id=?1 AND status='pending'
             AND run_at <= ?2",
            params![connection, Utc::now().timestamp_millis()],
            |row| row.get(0),
        )?;
        Ok(oldest.map(time))
    }

    pub fn subscription(&self, connection: &str, kind: &str) -> StoreResult<Subscription> {
        let db = self.db();
        db.execute(
            "INSERT OR IGNORE INTO subscriptions
             (connection_id, kind, client_state, next_attempt_ms) VALUES (?1,?2,?3,0)",
            params![
                connection,
                kind,
                format!("{}{}", Uuid::new_v4().simple(), Uuid::new_v4().simple())
            ],
        )?;
        db.query_row(
            "SELECT kind, connection_id, graph_id, client_state, expires_ms, next_attempt_ms,
               last_error FROM subscriptions WHERE connection_id=?1 AND kind=?2",
            params![connection, kind],
            subscription,
        )
    }

    pub fn subscription_by_graph_id(
        &self,
        connection: &str,
        graph_id: &str,
    ) -> StoreResult<Option<Subscription>> {
        self.db()
            .query_row(
                "SELECT kind, connection_id, graph_id, client_state, expires_ms, next_attempt_ms,
                   last_error FROM subscriptions WHERE connection_id=?1 AND graph_id=?2",
                params![connection, graph_id],
                subscription,
            )
            .optional()
    }

    pub fn subscriptions(&self, connection: &str) -> StoreResult<Vec<Subscription>> {
        let db = self.db();
        let mut statement = db.prepare(
            "SELECT kind, connection_id, graph_id, client_state, expires_ms, next_attempt_ms,
               last_error FROM subscriptions WHERE connection_id=?1 ORDER BY kind",
        )?;
        let rows = statement.query_map(params![connection], subscription)?;
        rows.collect()
    }

    pub fn save_subscription(&self, item: &Subscription) -> StoreResult<()> {
        self.db().execute(
            "UPDATE subscriptions SET graph_id=?1, expires_ms=?2, next_attempt_ms=?3, last_error=?4
             WHERE connection_id=?5 AND kind=?6",
            params![
                item.graph_id,
                item.expires.map(|time| time.timestamp_millis()),
                item.next_attempt.timestamp_millis(),
                item.last_error,
                item.connection_id,
                item.kind
            ],
        )?;
        Ok(())
    }

    pub fn drop_subscription(&self, connection: &str, kind: &str) -> StoreResult<()> {
        self.db().execute(
            "DELETE FROM subscriptions WHERE connection_id=?1 AND kind=?2",
            params![connection, kind],
        )?;
        Ok(())
    }
}

fn subscription(row: &Row<'_>) -> StoreResult<Subscription> {
    Ok(Subscription {
        kind: row.get(0)?,
        connection_id: row.get(1)?,
        graph_id: row.get(2)?,
        client_state: Secret::new(row.get::<_, String>(3)?),
        expires: row.get::<_, Option<i64>>(4)?.map(time),
        next_attempt: time(row.get(5)?),
        last_error: row.get(6)?,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn new_job(key: &str, lane: &str) -> NewJob<'static> {
        NewJob {
            connection_id: "a",
            interview_id: None,
            kind: "bot_message",
            key: key.into(),
            lane: lane.into(),
            payload: serde_json::json!({"text": "private"}),
            run_at: Utc::now() - Duration::seconds(1),
        }
    }

    #[test]
    fn a_key_runs_once_and_lanes_keep_order() {
        let store = TeamsStore::in_memory().unwrap();
        assert!(store.enqueue(&new_job("1", "x")).unwrap());
        assert!(!store.enqueue(&new_job("1", "x")).unwrap());
        assert!(store.enqueue(&new_job("2", "x")).unwrap());
        assert!(store.enqueue(&new_job("3", "y")).unwrap());
        let now = Utc::now();
        let first = store.claim(now, 10).unwrap();
        assert_eq!(first.len(), 2, "one per lane");
        // The first message failed, so the second must keep waiting behind it.
        store.fail(&first[0], "boom", false, now).unwrap();
        store.finish(first[1].id).unwrap();
        assert!(store.claim(now, 10).unwrap().is_empty());
        let later = store.claim(now + Duration::hours(1), 10).unwrap();
        assert_eq!(later[0].id, first[0].id);
    }

    #[test]
    fn repeated_failure_and_lost_workers_end_in_the_dead_letter_list() {
        let store = TeamsStore::in_memory().unwrap();
        store.enqueue(&new_job("1", "x")).unwrap();
        let mut now = Utc::now();
        for round in 1..=MAX_FAILURES {
            let claimed = store.claim(now, 1).unwrap();
            if round % 2 == 0 {
                store.fail(&claimed[0], "503", false, now).unwrap();
            }
            now += Duration::hours(2);
        }
        assert!(store.claim(now, 1).unwrap().is_empty());
        let dead = store.dead_letters("a").unwrap();
        assert_eq!(dead.len(), 1);
        assert!(store.dead_letters("b").unwrap().is_empty());
        assert!(!store.retry_dead("b", dead[0].id).unwrap());
        assert!(store.retry_dead("a", dead[0].id).unwrap());
    }
}
