"""Native ATS connectors: post interview updates as notes on the ATS record.

When a session is linked to an ATS (``PUT /sessions/{id}/ats-link`` with
``system`` set to ``greenhouse`` or ``lever``), these events add a note to the
candidate's record:

- ``session.completed``, ``review.recorded``, ``candidate.stage_changed``,
  ``assessment.submitted`` and ``integrity.identity_recorded``.

Notes carry the event, the stage, summary numbers and a link to the report.
They never carry transcript text, code, integrity event detail or self-ID
data. Connectors only write notes: they never move a candidate's stage in
the ATS or reject anyone; a person does that.

Jobs go through an outbox (``ats_sync_jobs``) with retries, like webhooks.

Credentials (per tenant in ``PYINTERVIEWBOT_ATS_CONNECTIONS``, a JSON object
keyed by tenant subject or ``"*"``, or single-tenant environment variables):

- Greenhouse Harvest v3 (OAuth client credentials):
  ``{"greenhouse": {"client_id", "client_secret", "user_id", "visibility"}}`` or
  ``GREENHOUSE_CLIENT_ID``, ``GREENHOUSE_CLIENT_SECRET``, ``GREENHOUSE_USER_ID``.
  The ATS link's ``candidate_id`` is the numeric candidate id;
  ``application_id`` is optional.
- Lever (API key): ``{"lever": {"api_key", "perform_as"}}`` or
  ``LEVER_API_KEY``, ``LEVER_PERFORM_AS``. The ATS link's ``application_id``
  is the opportunity id (falls back to ``candidate_id``).

``PYINTERVIEWBOT_REPORT_URL`` (optional), e.g.
``https://hiring.example.com/recruiter?session={session_id}``, adds a report
link to each note.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import httpx

from . import db

logger = logging.getLogger(__name__)

SYSTEMS = ("greenhouse", "lever")
SYNC_EVENTS = frozenset(
    {
        "session.completed",
        "review.recorded",
        "candidate.stage_changed",
        "assessment.submitted",
        "integrity.identity_recorded",
    }
)
MAX_ATTEMPTS = 6
BASE_BACKOFF_S = 30
TIMEOUT_S = 15.0
GREENHOUSE_TOKEN_URL = "https://auth.greenhouse.io/token"
GREENHOUSE_API = "https://harvest.greenhouse.io/v3"
LEVER_API = "https://api.lever.co/v1"

# Tests inject an httpx transport here.
transport: httpx.AsyncBaseTransport | None = None
_token_cache: dict[tuple[str, str], tuple[str, float]] = {}


class AtsError(Exception):
    def __init__(self, message: str, *, permanent: bool = False) -> None:
        """``permanent`` marks failures a retry cannot fix (bad id, bad request)."""
        super().__init__(message)
        self.permanent = permanent


def connection(tenant_subject: str, system: str) -> dict[str, str] | None:
    raw = os.environ.get("PYINTERVIEWBOT_ATS_CONNECTIONS", "").strip()
    if raw:
        try:
            config = json.loads(raw)
        except ValueError:
            logger.error("PYINTERVIEWBOT_ATS_CONNECTIONS is not valid JSON")
            return None
        tenant = config.get(tenant_subject) or config.get("*") or {}
        found = tenant.get(system)
        if found:
            return {key: str(value) for key, value in found.items()}
    if system == "greenhouse" and os.environ.get("GREENHOUSE_CLIENT_ID"):
        return {
            "client_id": os.environ["GREENHOUSE_CLIENT_ID"],
            "client_secret": os.environ.get("GREENHOUSE_CLIENT_SECRET", ""),
            "user_id": os.environ.get("GREENHOUSE_USER_ID", ""),
            "visibility": os.environ.get("GREENHOUSE_NOTE_VISIBILITY", "private"),
        }
    if system == "lever" and os.environ.get("LEVER_API_KEY"):
        return {
            "api_key": os.environ["LEVER_API_KEY"],
            "perform_as": os.environ.get("LEVER_PERFORM_AS", ""),
        }
    return None


def note_text(event: str, data: dict[str, Any]) -> str:
    stage = data.get("pipeline_stage")
    lines = {
        "session.completed": "AI interview completed.",
        "review.recorded": (
            f"A reviewer recorded '{data.get('decision')}' on '{data.get('node')}'."
        ),
        "candidate.stage_changed": (
            f"Stage changed from '{data.get('previous_stage')}' to '{stage}' by a person."
        ),
        "assessment.submitted": (
            f"Coding task '{data.get('task_id')}': {data.get('passed')}/{data.get('total')} "
            "tests passed."
        ),
        "integrity.identity_recorded": (
            f"Identity check ({data.get('provider')}): {data.get('identity_status')}."
        ),
    }
    parts = [f"PyInterviewBot: {lines.get(event, event)}"]
    if data.get("template_id"):
        parts.append(f"Interview: {data['template_id']}.")
    if stage and event != "candidate.stage_changed":
        parts.append(f"Stage: {stage}.")
    template = os.environ.get("PYINTERVIEWBOT_REPORT_URL", "").strip()
    if template and data.get("session_id"):
        parts.append(
            f"Evidence-linked report: {template.replace('{session_id}', str(data['session_id']))}"
        )
    parts.append("Decision support only; the hiring decision rests with a person.")
    return " ".join(parts)


async def enqueue(tenant_subject: str, event: str, data: dict[str, Any]) -> str | None:
    ats = data.get("ats") or {}
    system = (ats.get("system") or "").lower()
    if event not in SYNC_EVENTS or system not in SYSTEMS or not data.get("session_id"):
        return None
    if connection(tenant_subject, system) is None:
        return None
    job_id = f"ats_{uuid4().hex}"
    now = datetime.now(UTC).isoformat()
    async with db.connect() as conn:
        await conn.execute(
            "INSERT INTO ats_sync_jobs (id, session_id, tenant_subject, system, event, "
            "payload_json, status, attempts, next_attempt_at, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?)",
            (
                job_id,
                str(data["session_id"]),
                tenant_subject,
                system,
                event,
                json.dumps(data),
                now,
                now,
            ),
        )
        await conn.commit()
    return job_id


def _int_id(value: Any, name: str) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError) as exc:
        raise AtsError(
            f"{name} must be a numeric Greenhouse id", permanent=True
        ) from exc


def _raise_for(response: httpx.Response, system: str) -> None:
    if 200 <= response.status_code < 300:
        return
    permanent = response.status_code in {400, 403, 404, 422}
    raise AtsError(f"{system} returned {response.status_code}", permanent=permanent)


async def _greenhouse_token(client: httpx.AsyncClient, conn: dict[str, str]) -> str:
    key = (conn["client_id"], conn.get("user_id", ""))
    cached = _token_cache.get(key)
    if cached and cached[1] > time.time() + 60:
        return cached[0]
    form = {"grant_type": "client_credentials"}
    if conn.get("user_id"):
        form["sub"] = conn["user_id"]
    response = await client.post(
        GREENHOUSE_TOKEN_URL,
        data=form,
        auth=(conn["client_id"], conn.get("client_secret", "")),
    )
    _raise_for(response, "greenhouse auth")
    body = response.json()
    token = body["access_token"]
    _token_cache[key] = (token, time.time() + float(body.get("expires_in", 3600)))
    return token


async def _post_greenhouse(
    client: httpx.AsyncClient, conn: dict[str, str], data: dict[str, Any], text: str
) -> str | None:
    ats = data.get("ats") or {}
    note: dict[str, Any] = {
        "body": text,
        "visibility": conn.get("visibility") or "private",
        "note_type": "NOTE",
        "candidate_id": _int_id(ats.get("candidate_id"), "candidate_id"),
    }
    if ats.get("application_id"):
        note["application_id"] = _int_id(ats["application_id"], "application_id")
    if conn.get("user_id"):
        note["user_id"] = _int_id(conn["user_id"], "user_id")
    for attempt in range(2):
        token = await _greenhouse_token(client, conn)
        response = await client.post(
            f"{GREENHOUSE_API}/notes",
            json=note,
            headers={"authorization": f"Bearer {token}"},
        )
        if response.status_code == 401 and attempt == 0:
            _token_cache.pop((conn["client_id"], conn.get("user_id", "")), None)
            continue
        _raise_for(response, "greenhouse")
        return str(response.json().get("id", "")) or None
    raise AtsError("greenhouse rejected the token")


async def _post_lever(
    client: httpx.AsyncClient, conn: dict[str, str], data: dict[str, Any], text: str
) -> str | None:
    ats = data.get("ats") or {}
    opportunity = ats.get("application_id") or ats.get("candidate_id")
    if not opportunity:
        raise AtsError(
            "lever needs the opportunity id as application_id", permanent=True
        )
    params = {"perform_as": conn["perform_as"]} if conn.get("perform_as") else None
    response = await client.post(
        f"{LEVER_API}/opportunities/{opportunity}/notes",
        params=params,
        json={"value": text},
        auth=(conn["api_key"], ""),
    )
    _raise_for(response, "lever")
    try:
        return str((response.json().get("data") or {}).get("noteId") or "") or None
    except ValueError:
        return None


async def _run(job: dict[str, Any]) -> str | None:
    conn = connection(job["tenant_subject"], job["system"])
    if conn is None:
        raise AtsError(f"no {job['system']} connection configured", permanent=True)
    data = json.loads(job["payload_json"])
    text = note_text(job["event"], data)
    async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=transport) as client:
        if job["system"] == "greenhouse":
            return await _post_greenhouse(client, conn, data, text)
        return await _post_lever(client, conn, data, text)


async def dispatch_due(limit: int = 50) -> dict[str, int]:
    now = datetime.now(UTC)
    counts = {"synced": 0, "retrying": 0, "failed": 0}
    async with db.connect() as conn:
        conn.row_factory = None
        cursor = await conn.execute(
            "SELECT id, tenant_subject, system, event, payload_json, attempts "
            "FROM ats_sync_jobs WHERE status = 'pending' AND next_attempt_at <= ? "
            "ORDER BY created_at LIMIT ?",
            (now.isoformat(), limit),
        )
        jobs = [
            dict(
                zip(
                    (
                        "id",
                        "tenant_subject",
                        "system",
                        "event",
                        "payload_json",
                        "attempts",
                    ),
                    r,
                    strict=True,
                )
            )
            for r in await cursor.fetchall()
        ]
    for job in jobs:
        attempts = int(job["attempts"]) + 1
        try:
            external_id = await _run(job)
        except (AtsError, httpx.HTTPError, KeyError, ValueError) as exc:
            permanent = isinstance(exc, AtsError) and exc.permanent
            final = permanent or attempts >= MAX_ATTEMPTS
            backoff = timedelta(seconds=BASE_BACKOFF_S * (2 ** (attempts - 1)))
            await _update(
                job["id"],
                status="failed" if final else "pending",
                attempts=attempts,
                last_error=f"{type(exc).__name__}: {exc}"[:300],
                next_attempt_at=(now + backoff).isoformat(),
            )
            counts["failed" if final else "retrying"] += 1
            continue
        await _update(
            job["id"],
            status="synced",
            attempts=attempts,
            last_error=None,
            external_id=external_id,
            done_at=datetime.now(UTC).isoformat(),
        )
        counts["synced"] += 1
    return counts


async def _update(job_id: str, **fields: Any) -> None:
    columns = ", ".join(f"{name} = ?" for name in fields)
    async with db.connect() as conn:
        await conn.execute(
            f"UPDATE ats_sync_jobs SET {columns} WHERE id = ?",
            (*fields.values(), job_id),
        )
        await conn.commit()


async def list_jobs(tenant_subject: str, limit: int = 100) -> list[dict[str, Any]]:
    async with db.connect() as conn:
        cursor = await conn.execute(
            "SELECT id, session_id, system, event, status, attempts, last_error, external_id, "
            "created_at, done_at FROM ats_sync_jobs WHERE tenant_subject = ? "
            "ORDER BY created_at DESC LIMIT ?",
            (tenant_subject, limit),
        )
        names = (
            "id",
            "session_id",
            "system",
            "event",
            "status",
            "attempts",
            "last_error",
            "external_id",
            "created_at",
            "done_at",
        )
        return [dict(zip(names, r, strict=True)) for r in await cursor.fetchall()]


_background: set[asyncio.Task[Any]] = set()


def schedule_dispatch() -> None:
    try:
        task = asyncio.get_running_loop().create_task(dispatch_due())
    except RuntimeError:
        return
    _background.add(task)
    task.add_done_callback(_background.discard)


__all__ = [
    "SYNC_EVENTS",
    "SYSTEMS",
    "AtsError",
    "connection",
    "dispatch_due",
    "enqueue",
    "list_jobs",
    "note_text",
    "schedule_dispatch",
]
