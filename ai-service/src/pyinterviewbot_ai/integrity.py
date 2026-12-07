"""Interview integrity: consented browser signals, identity records, shared answers.

Principles:

- Browser activity (tab switches, focus loss, pastes, extra displays) is only
  stored after the candidate consents to monitoring. Without consent the
  endpoint refuses events and the report says monitoring was not consented.
- Identity verification is done by a specialist provider; this service
  records its outcome. No face, voice or document biometrics run here.
- Signals are prompts for human review, never automatic findings. Nothing
  here infers honesty from accent, tone, appearance or writing style, and
  there is no "AI-written answer" detector: those are unreliable and unfair.
- Every signal cites the concrete events or answers behind it.
- Device reuse: when the candidate consents, a keyed hash of their network
  address and browser is kept (never the raw address). The same device
  showing up for different candidates is a common sign of proxy interviewing;
  it can also be a shared office computer, so it is a review prompt only.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from . import db, recruiting_store
from .models import IntegrityEvent, IntegritySignal, IntegritySummary, TranscriptSegment

MAX_EVENTS_PER_SESSION = 1_000
LARGE_CODE_PASTE_CHARS = 200
LARGE_ANSWER_PASTE_CHARS = 400
TAB_SWITCH_MEDIUM = 3
HIDDEN_MS_MEDIUM = 60_000
SHARED_ANSWER_MIN_WORDS = 25
SHARED_ANSWER_JACCARD = 0.6
DEVICE_LOOKBACK_DAYS = 30
_SEVERITY_ORDER = {"none": 0, "low": 1, "medium": 2, "high": 3}


class IntegrityError(Exception):
    def __init__(self, message: str, status_code: int) -> None:
        """Carry the HTTP status the API should answer with."""
        super().__init__(message)
        self.status_code = status_code


async def record_events(session_id: UUID, events: list[IntegrityEvent]) -> int:
    consent = await recruiting_store.get_consent(session_id)
    if not consent:
        raise IntegrityError("candidate has not consented to integrity monitoring", 409)
    existing = await recruiting_store.count_events(session_id)
    room = MAX_EVENTS_PER_SESSION - existing
    if room <= 0:
        raise IntegrityError("integrity event limit reached for this session", 429)
    accepted = events[:room]
    await recruiting_store.add_events(
        session_id,
        [
            {
                "kind": event.kind,
                "at": event.at,
                "detail": {
                    key: value
                    for key, value in (
                        ("chars", event.chars),
                        ("duration_ms", event.duration_ms),
                        ("count", event.count),
                    )
                    if value is not None
                },
            }
            for event in accepted
        ],
    )
    return len(accepted)


async def _signal_key() -> bytes:
    async with db.connect() as conn:
        cursor = await conn.execute(
            "SELECT value FROM app_secrets WHERE name = 'signal_key'"
        )
        found = await cursor.fetchone()
        if found:
            return bytes.fromhex(found[0])
        key = secrets.token_hex(32)
        await conn.execute(
            "INSERT OR IGNORE INTO app_secrets (name, value, created_at) VALUES (?, ?, ?)",
            ("signal_key", key, db._now()),
        )
        await conn.commit()
        cursor = await conn.execute(
            "SELECT value FROM app_secrets WHERE name = 'signal_key'"
        )
        return bytes.fromhex((await cursor.fetchone())[0])


def _keyed(key: bytes, value: str) -> str:
    return hmac.new(key, value.encode(), hashlib.sha256).hexdigest()


async def record_device(
    session_id: UUID, owner_subject: str, address: str, user_agent: str
) -> None:
    """Store keyed hashes of the candidate's network address and browser."""
    key = await _signal_key()
    async with db.connect() as conn:
        await conn.execute(
            "INSERT OR REPLACE INTO device_signals (session_id, owner_subject, device_hash, "
            "network_hash, created_at) VALUES (?, ?, ?, ?, ?)",
            (
                str(session_id),
                owner_subject,
                _keyed(key, f"{address}|{user_agent[:400]}"),
                _keyed(key, address),
                db._now(),
            ),
        )
        await conn.commit()


async def device_reuse_signals(
    session_id: UUID, owner_subject: str
) -> list[IntegritySignal]:
    since = (datetime.now(UTC) - timedelta(days=DEVICE_LOOKBACK_DAYS)).isoformat()
    async with db.connect() as conn:
        cursor = await conn.execute(
            "SELECT d.device_hash, s.ats_candidate_id FROM device_signals d "
            "JOIN sessions s ON s.id = d.session_id WHERE d.session_id = ?",
            (str(session_id),),
        )
        mine = await cursor.fetchone()
        if mine is None:
            return []
        cursor = await conn.execute(
            "SELECT d.session_id, s.ats_candidate_id FROM device_signals d "
            "JOIN sessions s ON s.id = d.session_id "
            "WHERE d.owner_subject = ? AND d.device_hash = ? AND d.session_id != ? "
            "AND d.created_at >= ?",
            (owner_subject, mine[0], str(session_id), since),
        )
        others = await cursor.fetchall()
    if not others:
        return []
    my_candidate = mine[1] or ""
    different = [
        sid
        for sid, candidate in others
        if my_candidate and candidate and candidate != my_candidate
    ]
    if different:
        return [
            IntegritySignal(
                code="shared_device",
                severity="medium",
                message=(
                    f"The same browser and network were used for {len(different)} other "
                    "candidate(s) in the last 30 days, which can indicate someone interviewing "
                    "on others' behalf. It can also be a shared computer; check before concluding."
                ),
                evidence={
                    "other_candidates": len(different),
                    "sessions": different[:10],
                },
            )
        ]
    return [
        IntegritySignal(
            code="repeat_device",
            severity="low",
            message=(
                f"This device was used for {len(others)} other session(s) in the last 30 days; "
                "this may be a retake or a shared computer."
            ),
            evidence={"sessions": [sid for sid, _ in others][:10]},
        )
    ]


def _shingles(text: str, size: int = 5) -> set[tuple[str, ...]]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return {tuple(words[i : i + size]) for i in range(max(0, len(words) - size + 1))}


def shared_answer_signals(
    answers: list[TranscriptSegment],
    others: list[tuple[str, int, str]],
) -> list[IntegritySignal]:
    signals: list[IntegritySignal] = []
    other_shingles = [
        (sid, turn, _shingles(text))
        for sid, turn, text in others
        if len(text.split()) >= SHARED_ANSWER_MIN_WORDS
    ]
    for answer in answers:
        if len(answer.text.split()) < SHARED_ANSWER_MIN_WORDS:
            continue
        mine = _shingles(answer.text)
        if not mine:
            continue
        for sid, turn, theirs in other_shingles:
            if not theirs:
                continue
            overlap = len(mine & theirs) / len(mine | theirs)
            if overlap >= SHARED_ANSWER_JACCARD:
                signals.append(
                    IntegritySignal(
                        code="shared_answer",
                        severity="medium",
                        message=(
                            "This answer closely matches another candidate's answer; it may "
                            "have been shared or scripted. Compare both before drawing any "
                            "conclusion."
                        ),
                        evidence={
                            "turn": answer.turn_number,
                            "matching_session": sid,
                            "matching_turn": turn,
                            "similarity": round(overlap, 2),
                        },
                    )
                )
                break
    return signals


def event_signals(events: list[dict[str, Any]]) -> list[IntegritySignal]:
    signals: list[IntegritySignal] = []
    kinds = Counter(event["kind"] for event in events)
    hidden_ms = sum(
        int(event["detail"].get("duration_ms", 0))
        for event in events
        if event["kind"] == "tab_visible"
    )
    if kinds["tab_hidden"]:
        medium = kinds["tab_hidden"] >= TAB_SWITCH_MEDIUM or hidden_ms >= HIDDEN_MS_MEDIUM
        signals.append(
            IntegritySignal(
                code="tab_switching",
                severity="medium" if medium else "low",
                message="The interview tab was hidden during the session.",
                evidence={"times": kinds["tab_hidden"], "hidden_ms": hidden_ms},
            )
        )
    code_pastes = [
        int(e["detail"].get("chars", 0)) for e in events if e["kind"] == "code_paste"
    ]
    if any(chars >= LARGE_CODE_PASTE_CHARS for chars in code_pastes):
        signals.append(
            IntegritySignal(
                code="large_code_paste",
                severity="medium",
                message="A large block of code was pasted into the coding editor.",
                evidence={"largest_paste_chars": max(code_pastes), "pastes": len(code_pastes)},
            )
        )
    answer_pastes = [int(e["detail"].get("chars", 0)) for e in events if e["kind"] == "paste"]
    if any(chars >= LARGE_ANSWER_PASTE_CHARS for chars in answer_pastes):
        signals.append(
            IntegritySignal(
                code="large_text_paste",
                severity="low",
                message="A large block of text was pasted during the interview.",
                evidence={"largest_paste_chars": max(answer_pastes)},
            )
        )
    if kinds["multiple_displays"]:
        signals.append(
            IntegritySignal(
                code="multiple_displays",
                severity="low",
                message="The browser reported more than one display.",
                evidence={"reports": kinds["multiple_displays"]},
            )
        )
    if kinds["fullscreen_exit"]:
        signals.append(
            IntegritySignal(
                code="fullscreen_exit",
                severity="low",
                message="The candidate left full-screen mode.",
                evidence={"times": kinds["fullscreen_exit"]},
            )
        )
    if kinds["window_blur"] >= 5:
        signals.append(
            IntegritySignal(
                code="frequent_focus_loss",
                severity="low",
                message="The interview window frequently lost focus.",
                evidence={"times": kinds["window_blur"]},
            )
        )
    return signals


def _identity_signal(checks: list[dict[str, str]]) -> IntegritySignal | None:
    if not checks:
        return None
    latest = checks[-1]
    if latest["status"] == "failed":
        return IntegritySignal(
            code="identity_not_verified",
            severity="high",
            message="The identity provider could not verify the candidate.",
            evidence={"provider": latest["provider"], "reference": latest["reference"]},
        )
    return None


async def summarize(
    session_id: UUID,
    owner_subject: str,
    transcript: list[TranscriptSegment],
) -> IntegritySummary:
    consent = await recruiting_store.get_consent(session_id)
    events = await recruiting_store.list_events(session_id) if consent else []
    checks = await recruiting_store.list_identity_checks(session_id)
    answers = [seg for seg in transcript if seg.speaker == "candidate"]
    others = await recruiting_store.other_candidate_answers(session_id, owner_subject)

    signals = (
        event_signals(events)
        + shared_answer_signals(answers, others)
        + (await device_reuse_signals(session_id, owner_subject) if consent else [])
    )
    identity = _identity_signal(checks)
    if identity is not None:
        signals.insert(0, identity)
    risk = max((s.severity for s in signals), key=_SEVERITY_ORDER.__getitem__, default="none")
    latest = checks[-1] if checks else None
    return IntegritySummary(
        monitoring_consented=consent,
        identity_status=latest["status"] if latest else "not_performed",
        identity_provider=latest["provider"] if latest else None,
        event_counts=dict(Counter(event["kind"] for event in events)),
        signals=signals,
        risk_level=risk,
    )


__all__ = [
    "IntegrityError",
    "device_reuse_signals",
    "event_signals",
    "record_device",
    "record_events",
    "shared_answer_signals",
    "summarize",
]
