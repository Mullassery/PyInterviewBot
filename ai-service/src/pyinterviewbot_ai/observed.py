"""Interviews that people held themselves, assessed from a meeting transcript.

A channel adapter delivers a provider-neutral transcript. This module stores
every timed segment as received, derives interview turns from it, and grades
the candidate's answers with the same independent scorer that conducted
interviews use.

Rules:

- Nothing is stored without recorded consent, and withdrawing it removes the
  transcript and everything derived from it.
- Only speech attributed to the candidate is graded. An unknown speaker stays
  unknown until a recruiter says who it was.
- A changed transcript or speaker mapping rebuilds all turns and grades again,
  so a report never mixes two readings of one meeting.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from itertools import groupby
from typing import Any
from uuid import UUID

import aiosqlite

from . import agent, channels, db, scoring
from . import workflow_routing as routing
from .evidence import EvidenceGraphState
from .models import (
    MeetingSource,
    MeetingTranscript,
    ObservedInterview,
    ObservedStatus,
    SpeakerRole,
    SpeakerSummary,
    TranscriptUnavailableReason,
)

logger = logging.getLogger(__name__)

# Pauses before grading an answer again when the grader fails.
RETRY_DELAYS_S = (2.0, 10.0)
LEASE = timedelta(minutes=10)


class ObservedError(channels.ChannelError):
    status_code = 409


def _label_key(label: str) -> str:
    return " ".join(label.split()).casefold()


async def is_observed(session_id: UUID) -> bool:
    async with db.connect() as conn:
        cursor = await conn.execute(
            "SELECT 1 FROM observed_interviews WHERE session_id = ?", (str(session_id),)
        )
        return await cursor.fetchone() is not None


async def create(session_id: UUID, candidate_name: str | None) -> None:
    async with db.connect() as conn:
        await conn.execute(
            "INSERT INTO observed_interviews (session_id, status, updated_at) "
            "VALUES (?, 'awaiting_transcript', ?)",
            (str(session_id), db._now()),
        )
        await conn.commit()
    if candidate_name:
        # The grader removes this name from answers before it reads them.
        await db.create_interview_metadata(session_id, {"candidate_name": candidate_name})


async def _session(owner_subject: str, channel: str, external_id: str) -> UUID:
    channels.validate_channel(channel)
    found = await db.get_channel_session(owner_subject, channel, external_id)
    row = await db.get_session_row(UUID(found)) if found else None
    if row is None or row["owner_subject"] != owner_subject:
        raise channels.ChannelNotFoundError("unknown interview session")
    session_id = UUID(found)
    if not await is_observed(session_id):
        raise ObservedError("this interview is conducted by the interviewer agent")
    return session_id


async def _clear_derived(conn: aiosqlite.Connection, session_id: str) -> None:
    """Remove turns and grades. Coding results do not come from the transcript."""
    await conn.execute("DELETE FROM transcript_segments WHERE session_id = ?", (session_id,))
    await conn.execute("DELETE FROM turn_actions WHERE session_id = ?", (session_id,))
    await conn.execute(
        "DELETE FROM evidence WHERE session_id = ? AND COALESCE(graded_by, '') != 'code_tests'",
        (session_id,),
    )


async def _rebuild(conn: aiosqlite.Connection, session_id: str) -> None:
    """Derive turns from all segments and queue grading.

    Numbering matches conducted interviews: answer ``n`` has turn ``n`` and the
    speech before it has turn ``n - 1``.
    """
    await _clear_derived(conn, session_id)
    cursor = await conn.execute(
        "SELECT g.transcript_id, g.idx, COALESCE(m.role, g.role), g.text "
        "FROM meeting_segments g JOIN meeting_transcripts t "
        "ON t.session_id = g.session_id AND t.transcript_id = g.transcript_id "
        "LEFT JOIN speaker_mappings m "
        "ON m.session_id = g.session_id AND m.label_key = g.label_key "
        "WHERE g.session_id = ? "
        "ORDER BY COALESCE(t.started_at_ms, 0), g.transcript_id, g.idx",
        (session_id,),
    )
    segments = await cursor.fetchall()
    now = db._now()
    turn = 0
    for role, group in groupby(segments, key=lambda segment: segment[2]):
        spoken = list(group)
        if role == "candidate":
            turn += 1
        await conn.execute(
            "INSERT INTO transcript_segments (session_id, turn_number, speaker, text, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (session_id, turn, role, " ".join(segment[3] for segment in spoken), now),
        )
        await conn.executemany(
            "UPDATE meeting_segments SET turn_number = ? "
            "WHERE session_id = ? AND transcript_id = ? AND idx = ?",
            [(turn, session_id, segment[0], segment[1]) for segment in spoken],
        )
    await conn.execute(
        "UPDATE sessions SET turn_count = ? WHERE id = ?", (turn, session_id)
    )
    await conn.execute(
        "UPDATE observed_interviews SET status = 'scoring', revision = revision + 1, "
        "lease_until = NULL, updated_at = ? WHERE session_id = ?",
        (now, session_id),
    )


async def receive_transcript(
    channel: str, external_id: str, transcript: MeetingTranscript, *, owner_subject: str
) -> tuple[UUID, bool]:
    """Store a transcript. Returns the session and whether anything changed."""
    session_id = await _session(owner_subject, channel, external_id)
    sid = str(session_id)
    digest = hashlib.sha256(transcript.model_dump_json().encode()).hexdigest()
    async with db.connect() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        cursor = await conn.execute(
            "SELECT content_hash FROM meeting_transcripts "
            "WHERE session_id = ? AND transcript_id = ?",
            (sid, transcript.transcript_id),
        )
        known = await cursor.fetchone()
        await conn.execute(
            "UPDATE observed_interviews SET reason = NULL WHERE session_id = ?", (sid,)
        )
        if known and known[0] == digest:
            await conn.commit()
            return session_id, False
        await conn.execute(
            "DELETE FROM meeting_segments WHERE session_id = ? AND transcript_id = ?",
            (sid, transcript.transcript_id),
        )
        await conn.execute(
            "INSERT OR REPLACE INTO meeting_transcripts (session_id, transcript_id, provider, "
            "content_hash, started_at_ms, issues_json, received_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                sid,
                transcript.transcript_id,
                transcript.provider,
                digest,
                transcript.started_at_ms,
                json.dumps(transcript.issues),
                db._now(),
            ),
        )
        await conn.executemany(
            "INSERT INTO meeting_segments (session_id, transcript_id, idx, start_ms, end_ms, "
            "speaker_label, label_key, role, basis, confidence, text) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    sid,
                    transcript.transcript_id,
                    segment.index,
                    segment.start_ms,
                    segment.end_ms,
                    segment.speaker_label,
                    _label_key(segment.speaker_label) if segment.speaker_label else None,
                    segment.role,
                    segment.basis,
                    segment.confidence,
                    segment.text,
                )
                for segment in transcript.segments
            ],
        )
        await _rebuild(conn, sid)
        await conn.commit()
    await db.record_ai_audit(
        action="transcript.receive",
        actor_subject=owner_subject,
        tenant_subject=owner_subject,
        target_type="session",
        target_id=sid,
        details={
            "channel": channel,
            "segments": len(transcript.segments),
            "issues": transcript.issues,
        },
    )
    schedule_scoring()
    return session_id, True


async def transcript_unavailable(
    channel: str,
    external_id: str,
    reason: TranscriptUnavailableReason,
    *,
    owner_subject: str,
) -> UUID:
    """Record why there is no transcript. ``consent_declined`` also purges."""
    session_id = await _session(owner_subject, channel, external_id)
    sid = str(session_id)
    async with db.connect() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        if reason == "consent_declined":
            await _clear_derived(conn, sid)
            # Review notes can quote what was said.
            for table in (
                "meeting_segments",
                "meeting_transcripts",
                "speaker_mappings",
                "review_corrections",
            ):
                await conn.execute(f"DELETE FROM {table} WHERE session_id = ?", (sid,))
            await conn.execute("UPDATE sessions SET turn_count = 0 WHERE id = ?", (sid,))
        await conn.execute(
            "UPDATE observed_interviews SET reason = ?, revision = revision + ?, "
            "status = CASE WHEN EXISTS (SELECT 1 FROM meeting_transcripts t "
            "WHERE t.session_id = observed_interviews.session_id) THEN status "
            "ELSE 'unavailable' END, updated_at = CASE WHEN ? THEN ? ELSE updated_at END "
            "WHERE session_id = ?",
            (
                reason,
                int(reason == "consent_declined"),
                reason == "consent_declined",
                db._now(),
                sid,
            ),
        )
        await conn.commit()
    await db.record_ai_audit(
        action="transcript.purge" if reason == "consent_declined" else "transcript.unavailable",
        actor_subject=owner_subject,
        tenant_subject=owner_subject,
        target_type="session",
        target_id=sid,
        details={"channel": channel, "reason": reason},
    )
    return session_id


async def speakers(session_id: UUID) -> list[SpeakerSummary]:
    async with db.connect() as conn:
        cursor = await conn.execute(
            "SELECT MIN(g.speaker_label), COALESCE(m.role, g.role) AS said_by, MIN(g.basis), "
            "MAX(g.confidence), COUNT(*), MAX(m.role IS NOT NULL) "
            "FROM meeting_segments g LEFT JOIN speaker_mappings m "
            "ON m.session_id = g.session_id AND m.label_key = g.label_key "
            "WHERE g.session_id = ? GROUP BY g.label_key, said_by ORDER BY COUNT(*) DESC",
            (str(session_id),),
        )
        return [
            SpeakerSummary(
                label=row[0],
                role=row[1],
                basis="recruiter" if row[5] else row[2],
                confidence="high" if row[5] else row[3],
                segments=row[4],
            )
            for row in await cursor.fetchall()
        ]


async def map_speaker(session_id: UUID, label: str, role: SpeakerRole, actor: str) -> None:
    """Apply a recruiter's statement of who a speaker label was."""
    sid, key = str(session_id), _label_key(label)
    async with db.connect() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        cursor = await conn.execute(
            "SELECT m.role FROM meeting_segments g LEFT JOIN speaker_mappings m "
            "ON m.session_id = g.session_id AND m.label_key = g.label_key "
            "WHERE g.session_id = ? AND g.label_key = ? LIMIT 1",
            (sid, key),
        )
        known = await cursor.fetchone()
        if known is None:
            raise channels.ChannelNotFoundError("no speaker has that label")
        if known[0] == role:
            return
        await conn.execute(
            "INSERT OR REPLACE INTO speaker_mappings "
            "(session_id, label_key, role, mapped_by, created_at) VALUES (?, ?, ?, ?, ?)",
            (sid, key, role, actor, db._now()),
        )
        await _rebuild(conn, sid)
        await conn.commit()
    schedule_scoring()


# ---------------------------------------------------------------- grading


async def _claim() -> tuple[str, int] | None:
    now = datetime.now(UTC)
    async with db.connect() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        cursor = await conn.execute(
            "SELECT session_id, revision FROM observed_interviews WHERE status = 'scoring' "
            "AND (lease_until IS NULL OR lease_until < ?) ORDER BY updated_at LIMIT 1",
            (now.isoformat(),),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        await conn.execute(
            "UPDATE observed_interviews SET lease_until = ? WHERE session_id = ?",
            ((now + LEASE).isoformat(), row[0]),
        )
        await conn.commit()
        return row[0], row[1]


async def _current(conn: aiosqlite.Connection, sid: str, revision: int) -> bool:
    """Extend our lease, unless the turns changed and this run is out of date."""
    cursor = await conn.execute(
        "UPDATE observed_interviews SET lease_until = ? "
        "WHERE session_id = ? AND revision = ? AND status = 'scoring'",
        ((datetime.now(UTC) + LEASE).isoformat(), sid, revision),
    )
    return cursor.rowcount == 1


async def _grade(template: Any, graph: EvidenceGraphState, **answer: Any) -> scoring.ScoringOutcome:
    for delay in RETRY_DELAYS_S:
        outcome = await scoring.score_answer(template, graph, **answer)
        if outcome.error is None:
            return outcome
        await asyncio.sleep(delay)
    return await scoring.score_answer(template, graph, **answer)


async def _record(
    sid: str, revision: int, turn: int, competency: str, outcome: scoring.ScoringOutcome
) -> bool:
    """Store one answer's grades, or nothing if the transcript changed meanwhile."""
    async with db.connect() as conn:
        await conn.execute("BEGIN IMMEDIATE")
        if not await _current(conn, sid, revision):
            return False
        now = db._now()
        for scored in outcome.updates:
            update = scored.update
            await conn.execute(
                "INSERT INTO evidence (session_id, competency, node, status, note, "
                "turn_number, created_at, score, confidence, missing, graded_by, "
                "grader_model, quote, quote_verified) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    sid,
                    competency,
                    update.node,
                    update.status,
                    update.note,
                    turn,
                    now,
                    update.score,
                    update.confidence,
                    update.missing,
                    scored.graded_by,
                    scored.grader_model,
                    update.quote,
                    scored.quote_verified,
                ),
            )
        await conn.execute(
            "INSERT INTO turn_actions (session_id, turn_number, requested_action, "
            "applied_action, scoring_error, created_at) "
            "VALUES (?, ?, 'observed', 'observed', ?, ?)",
            (sid, turn, outcome.error, now),
        )
        await conn.commit()
    return True


async def _score_session(sid: str, revision: int) -> None:
    session_id = UUID(sid)
    row = await db.get_session_row(session_id)
    if row is None:
        return
    template = routing.session_template(row)
    transcript = await db.get_transcript(session_id)
    done = {action.turn_number for action in await db.get_turn_actions(session_id)}
    graph = EvidenceGraphState(node_specs={node.id: node.description for node in template.nodes})
    for record in await db.get_evidence(session_id):
        graph.apply(record.node, record.status, record.note)
    metadata = await db.get_interview_metadata(session_id) or {}
    names = tuple(name for name in [metadata.get("candidate_name")] if name)
    earlier: list[str] = []
    for answer in (segment for segment in transcript if segment.speaker == "candidate"):
        turn = answer.turn_number
        if turn not in done:
            question = " ".join(
                segment.text
                for segment in transcript
                if segment.turn_number == turn - 1 and segment.speaker == "interviewer"
            )
            outcome = await _grade(
                template,
                graph,
                question=question,
                answer=answer.text,
                earlier_answers=earlier,
                turn_number=turn,
                candidate_names=names,
            )
            if not await _record(sid, revision, turn, template.competency, outcome):
                return
            for scored in outcome.updates:
                graph.apply(scored.update.node, scored.update.status, scored.update.note)
        earlier.append(answer.text)
    async with db.connect() as conn:
        cursor = await conn.execute(
            "UPDATE observed_interviews SET status = 'scored', lease_until = NULL "
            "WHERE session_id = ? AND revision = ? AND status = 'scoring'",
            (sid, revision),
        )
        if cursor.rowcount == 0:
            return
        await conn.execute("UPDATE sessions SET is_complete = 1 WHERE id = ?", (sid,))
        await conn.commit()
    if not row["is_complete"]:
        await agent.on_complete(session_id)


async def score_pending() -> int:
    """Grade every interview that is waiting. Safe to stop and repeat."""
    count = 0
    while (claimed := await _claim()) is not None:
        count += 1
        try:
            await _score_session(*claimed)
        except Exception:
            # The lease keeps this one from blocking the others until it expires.
            logger.exception("grading observed interview %s failed", claimed[0])
    return count


_tasks: set[asyncio.Task[int]] = set()


def schedule_scoring() -> None:
    task = asyncio.get_running_loop().create_task(score_pending())
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def scoring_loop(interval_s: float) -> None:  # pragma: no cover - timing loop
    """Pick up work that a restart interrupted."""
    while True:
        try:
            await score_pending()
        except Exception:
            logger.exception("observed interview grading pass failed")
        await asyncio.sleep(interval_s)


# ---------------------------------------------------------------- report


async def load(session_id: UUID) -> ObservedInterview | None:
    """Everything the report needs to cite and qualify a meeting transcript."""
    sid = str(session_id)
    async with db.connect() as conn:
        conn.row_factory = aiosqlite.Row
        cursor = await conn.execute(
            "SELECT status, reason, updated_at FROM observed_interviews WHERE session_id = ?",
            (sid,),
        )
        state: Any = await cursor.fetchone()
        if state is None:
            return None
        cursor = await conn.execute(
            "SELECT provider, issues_json FROM meeting_transcripts WHERE session_id = ?", (sid,)
        )
        transcripts = await cursor.fetchall()
        cursor = await conn.execute(
            "SELECT g.transcript_id, g.turn_number, g.start_ms, g.end_ms, g.text, "
            "CASE WHEN m.role IS NULL THEN g.confidence ELSE 'high' END AS confidence "
            "FROM meeting_segments g JOIN meeting_transcripts t "
            "ON t.session_id = g.session_id AND t.transcript_id = g.transcript_id "
            "LEFT JOIN speaker_mappings m "
            "ON m.session_id = g.session_id AND m.label_key = g.label_key "
            "WHERE g.session_id = ? AND COALESCE(m.role, g.role) = 'candidate' "
            "ORDER BY COALESCE(t.started_at_ms, 0), g.transcript_id, g.idx",
            (sid,),
        )
        sources: dict[int, list[MeetingSource]] = {}
        for row in await cursor.fetchall():
            sources.setdefault(row["turn_number"], []).append(
                MeetingSource(
                    transcript_id=row["transcript_id"],
                    start_ms=row["start_ms"],
                    end_ms=row["end_ms"],
                    speaker_confidence=row["confidence"],
                    text=row["text"],
                )
            )
        cursor = await conn.execute(
            "SELECT COUNT(*) FROM meeting_segments g LEFT JOIN speaker_mappings m "
            "ON m.session_id = g.session_id AND m.label_key = g.label_key "
            "WHERE g.session_id = ? AND COALESCE(m.role, g.role) = 'unknown'",
            (sid,),
        )
        unknown = (await cursor.fetchone())[0]
    status: ObservedStatus = state["status"]
    return ObservedInterview(
        status=status,
        reason=state["reason"],
        updated_at=state["updated_at"],
        providers=sorted({row["provider"] for row in transcripts}),
        transcripts=len(transcripts),
        issues=sorted({issue for row in transcripts for issue in json.loads(row["issues_json"])}),
        unattributed_segments=unknown,
        sources=sources,
    )


__all__ = [
    "ObservedError",
    "create",
    "is_observed",
    "load",
    "map_speaker",
    "receive_transcript",
    "schedule_scoring",
    "score_pending",
    "scoring_loop",
    "speakers",
    "transcript_unavailable",
]
