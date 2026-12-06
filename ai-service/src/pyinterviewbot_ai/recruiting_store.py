"""Persistence for assessments, integrity, pipeline stages and webhooks.

Tables are created by ``db.init_db``; every per-session table is purged by
``db.delete_session``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import aiosqlite

from . import db


def _now() -> str:
    return db._now()


# ------------------------------------------------------------ submissions


@dataclass(frozen=True)
class SubmissionRow:
    id: int
    task_id: str
    node: str
    language: str
    code: str
    passed: int
    total: int
    hidden_passed: int
    hidden_total: int
    compile_error: str | None
    timed_out: bool
    backend: str
    duration_ms: int
    results: list[dict[str, Any]]
    created_at: str


async def record_submission(session_id: UUID, row: dict[str, Any]) -> int:
    async with db.connect() as conn:
        cursor = await conn.execute(
            "INSERT INTO coding_submissions (session_id, task_id, node, language, code, "
            "passed, total, hidden_passed, hidden_total, compile_error, timed_out, backend, "
            "duration_ms, results_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(session_id),
                row["task_id"],
                row["node"],
                row["language"],
                row["code"],
                row["passed"],
                row["total"],
                row["hidden_passed"],
                row["hidden_total"],
                row["compile_error"],
                int(row["timed_out"]),
                row["backend"],
                row["duration_ms"],
                json.dumps(row["results"]),
                _now(),
            ),
        )
        await conn.commit()
        return int(cursor.lastrowid or 0)


async def list_submissions(session_id: UUID, task_id: str | None = None) -> list[SubmissionRow]:
    query = "SELECT * FROM coding_submissions WHERE session_id = ?"
    params: list[Any] = [str(session_id)]
    if task_id is not None:
        query += " AND task_id = ?"
        params.append(task_id)
    async with db.connect() as conn:
        conn.row_factory = aiosqlite.Row
        cursor = await conn.execute(query + " ORDER BY id ASC", params)
        rows = await cursor.fetchall()
    return [
        SubmissionRow(
            id=r["id"],
            task_id=r["task_id"],
            node=r["node"],
            language=r["language"],
            code=r["code"],
            passed=r["passed"],
            total=r["total"],
            hidden_passed=r["hidden_passed"],
            hidden_total=r["hidden_total"],
            compile_error=r["compile_error"],
            timed_out=bool(r["timed_out"]),
            backend=r["backend"],
            duration_ms=r["duration_ms"],
            results=json.loads(r["results_json"]),
            created_at=r["created_at"],
        )
        for r in rows
    ]


# -------------------------------------------------------------- integrity


async def set_consent(session_id: UUID, monitoring: bool) -> None:
    async with db.connect() as conn:
        await conn.execute(
            "INSERT INTO integrity_consent (session_id, monitoring, consented_at) "
            "VALUES (?, ?, ?) ON CONFLICT(session_id) DO UPDATE SET "
            "monitoring = excluded.monitoring, consented_at = excluded.consented_at",
            (str(session_id), int(monitoring), _now()),
        )
        await conn.commit()


async def get_consent(session_id: UUID) -> bool | None:
    async with db.connect() as conn:
        cursor = await conn.execute(
            "SELECT monitoring FROM integrity_consent WHERE session_id = ?",
            (str(session_id),),
        )
        row = await cursor.fetchone()
    return None if row is None else bool(row[0])


async def count_events(session_id: UUID) -> int:
    async with db.connect() as conn:
        cursor = await conn.execute(
            "SELECT COUNT(*) FROM integrity_events WHERE session_id = ?", (str(session_id),)
        )
        row = await cursor.fetchone()
    return int(row[0]) if row else 0


async def add_events(session_id: UUID, events: list[dict[str, Any]]) -> None:
    now = _now()
    async with db.connect() as conn:
        await conn.executemany(
            "INSERT INTO integrity_events (session_id, kind, detail_json, client_ts, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (str(session_id), e["kind"], json.dumps(e["detail"]), e.get("at"), now)
                for e in events
            ],
        )
        await conn.commit()


async def list_events(session_id: UUID) -> list[dict[str, Any]]:
    async with db.connect() as conn:
        conn.row_factory = aiosqlite.Row
        cursor = await conn.execute(
            "SELECT kind, detail_json, client_ts, created_at FROM integrity_events "
            "WHERE session_id = ? ORDER BY id ASC",
            (str(session_id),),
        )
        rows = await cursor.fetchall()
    return [
        {
            "kind": r["kind"],
            "detail": json.loads(r["detail_json"]),
            "at": r["client_ts"],
            "received_at": r["created_at"],
        }
        for r in rows
    ]


async def add_identity_check(session_id: UUID, check: dict[str, str]) -> None:
    async with db.connect() as conn:
        await conn.execute(
            "INSERT INTO identity_checks (session_id, provider, status, reference, detail, "
            "recorded_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                str(session_id),
                check["provider"],
                check["status"],
                check.get("reference", ""),
                check.get("detail", ""),
                check["recorded_by"],
                _now(),
            ),
        )
        await conn.commit()


async def list_identity_checks(session_id: UUID) -> list[dict[str, str]]:
    async with db.connect() as conn:
        conn.row_factory = aiosqlite.Row
        cursor = await conn.execute(
            "SELECT provider, status, reference, detail, recorded_by, created_at "
            "FROM identity_checks WHERE session_id = ? ORDER BY id ASC",
            (str(session_id),),
        )
        return [dict(r) for r in await cursor.fetchall()]


async def other_candidate_answers(
    session_id: UUID, owner_subject: str, limit: int = 2_000
) -> list[tuple[str, int, str]]:
    """Recent candidate answers from the same tenant's other sessions."""
    async with db.connect() as conn:
        cursor = await conn.execute(
            "SELECT t.session_id, t.turn_number, t.text FROM transcript_segments t "
            "JOIN sessions s ON s.id = t.session_id "
            "WHERE t.speaker = 'candidate' AND s.owner_subject = ? AND t.session_id != ? "
            "ORDER BY t.id DESC LIMIT ?",
            (owner_subject, str(session_id), limit),
        )
        return [(r[0], int(r[1]), r[2]) for r in await cursor.fetchall()]


# --------------------------------------------------------------- pipeline


async def set_stage(
    session_id: UUID, from_stage: str | None, to_stage: str, actor: str, note: str
) -> None:
    async with db.connect() as conn:
        await conn.execute(
            "UPDATE sessions SET pipeline_stage = ? WHERE id = ?", (to_stage, str(session_id))
        )
        await conn.execute(
            "INSERT INTO pipeline_history (session_id, from_stage, to_stage, actor, note, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (str(session_id), from_stage, to_stage, actor, note, _now()),
        )
        await conn.commit()


async def stage_history(session_id: UUID) -> list[dict[str, str | None]]:
    async with db.connect() as conn:
        conn.row_factory = aiosqlite.Row
        cursor = await conn.execute(
            "SELECT from_stage, to_stage, actor, note, created_at FROM pipeline_history "
            "WHERE session_id = ? ORDER BY id ASC",
            (str(session_id),),
        )
        return [dict(r) for r in await cursor.fetchall()]


async def set_ats_link(
    session_id: UUID, system: str, candidate_id: str, application_id: str
) -> None:
    async with db.connect() as conn:
        await conn.execute(
            "UPDATE sessions SET ats_system = ?, ats_candidate_id = ?, ats_application_id = ? "
            "WHERE id = ?",
            (system, candidate_id, application_id, str(session_id)),
        )
        await conn.commit()


# --------------------------------------------------------------- webhooks


async def create_subscription(
    tenant_subject: str, url: str, events: list[str], secret: str
) -> str:
    subscription_id = str(uuid4())
    async with db.connect() as conn:
        await conn.execute(
            "INSERT INTO webhook_subscriptions (id, tenant_subject, url, events_json, secret, "
            "active, created_at) VALUES (?, ?, ?, ?, ?, 1, ?)",
            (subscription_id, tenant_subject, url, json.dumps(sorted(events)), secret, _now()),
        )
        await conn.commit()
    return subscription_id


async def list_subscriptions(
    tenant_subject: str | None = None, *, active_only: bool = False
) -> list[dict[str, Any]]:
    query = "SELECT * FROM webhook_subscriptions WHERE 1 = 1"
    params: list[Any] = []
    if tenant_subject is not None:
        query += " AND tenant_subject = ?"
        params.append(tenant_subject)
    if active_only:
        query += " AND active = 1"
    async with db.connect() as conn:
        conn.row_factory = aiosqlite.Row
        cursor = await conn.execute(query + " ORDER BY created_at ASC", params)
        rows = await cursor.fetchall()
    return [
        {
            "id": r["id"],
            "tenant_subject": r["tenant_subject"],
            "url": r["url"],
            "events": json.loads(r["events_json"]),
            "secret": r["secret"],
            "active": bool(r["active"]),
            "created_at": r["created_at"],
        }
        for r in rows
    ]


async def deactivate_subscription(tenant_subject: str, subscription_id: str) -> bool:
    async with db.connect() as conn:
        cursor = await conn.execute(
            "UPDATE webhook_subscriptions SET active = 0 WHERE id = ? AND tenant_subject = ?",
            (subscription_id, tenant_subject),
        )
        await conn.commit()
        return cursor.rowcount > 0


async def enqueue_delivery(
    subscription_id: str, tenant_subject: str, event: str, payload: dict[str, Any]
) -> str:
    delivery_id = str(uuid4())
    now = _now()
    async with db.connect() as conn:
        await conn.execute(
            "INSERT INTO webhook_deliveries (id, subscription_id, tenant_subject, event, "
            "payload_json, status, attempts, next_attempt_at, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'pending', 0, ?, ?)",
            (delivery_id, subscription_id, tenant_subject, event, json.dumps(payload), now, now),
        )
        await conn.commit()
    return delivery_id


async def due_deliveries(now_iso: str, limit: int = 50) -> list[dict[str, Any]]:
    async with db.connect() as conn:
        conn.row_factory = aiosqlite.Row
        cursor = await conn.execute(
            "SELECT d.*, s.url, s.secret, s.active FROM webhook_deliveries d "
            "JOIN webhook_subscriptions s ON s.id = d.subscription_id "
            "WHERE d.status = 'pending' AND d.next_attempt_at <= ? "
            "ORDER BY d.created_at ASC LIMIT ?",
            (now_iso, limit),
        )
        return [dict(r) for r in await cursor.fetchall()]


async def update_delivery(delivery_id: str, **fields: Any) -> None:
    allowed = {
        "status",
        "attempts",
        "next_attempt_at",
        "last_error",
        "response_status",
        "delivered_at",
    }
    keys = [key for key in fields if key in allowed]
    if not keys:
        return
    assignments = ", ".join(f"{key} = ?" for key in keys)
    async with db.connect() as conn:
        await conn.execute(
            f"UPDATE webhook_deliveries SET {assignments} WHERE id = ?",
            [*(fields[key] for key in keys), delivery_id],
        )
        await conn.commit()


async def list_deliveries(tenant_subject: str, limit: int = 100) -> list[dict[str, Any]]:
    async with db.connect() as conn:
        conn.row_factory = aiosqlite.Row
        cursor = await conn.execute(
            "SELECT id, subscription_id, event, status, attempts, next_attempt_at, last_error, "
            "response_status, created_at, delivered_at FROM webhook_deliveries "
            "WHERE tenant_subject = ? ORDER BY created_at DESC LIMIT ?",
            (tenant_subject, limit),
        )
        return [dict(r) for r in await cursor.fetchall()]
