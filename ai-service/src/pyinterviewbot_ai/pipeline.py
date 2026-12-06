"""Candidate pipeline stages with human-only hiring decisions.

The system moves a session through ``in_progress`` and ``completed`` on its
own. Every decision stage (``advanced``, ``rejected``, ``hired``) and every
review stage can only be set by an authenticated recruiter, and each change
is recorded with its actor. Nothing here rejects a candidate automatically.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from . import recruiting_store, webhooks

SYSTEM_STAGES = frozenset({"in_progress", "completed"})
TERMINAL_STAGES = frozenset({"rejected", "withdrawn", "hired"})
TRANSITIONS: dict[str, frozenset[str]] = {
    "invited": frozenset({"in_progress", "withdrawn"}),
    "in_progress": frozenset({"completed", "on_hold", "withdrawn"}),
    "completed": frozenset({"under_review", "on_hold", "advanced", "rejected", "withdrawn"}),
    "under_review": frozenset({"on_hold", "advanced", "rejected", "withdrawn"}),
    "on_hold": frozenset({"under_review", "advanced", "rejected", "withdrawn"}),
    "advanced": frozenset({"hired", "rejected", "withdrawn", "on_hold"}),
    "rejected": frozenset({"under_review"}),
    "withdrawn": frozenset(),
    "hired": frozenset(),
}


class StageError(Exception):
    def __init__(self, message: str, status_code: int = 409) -> None:
        """Carry the HTTP status the API should answer with."""
        super().__init__(message)
        self.status_code = status_code


def current_stage(row: Any) -> str:
    stage = row["pipeline_stage"] if "pipeline_stage" in row.keys() else None
    if stage:
        return str(stage)
    return "completed" if row["is_complete"] else "in_progress"


async def change_stage(
    session_id: UUID,
    row: Any,
    to_stage: str,
    *,
    actor: str,
    note: str = "",
    system: bool = False,
) -> str:
    from_stage = current_stage(row)
    if to_stage == from_stage:
        return from_stage
    if not system and to_stage in SYSTEM_STAGES:
        raise StageError(f"'{to_stage}' is set by the interview itself, not manually")
    if to_stage not in TRANSITIONS.get(from_stage, frozenset()):
        raise StageError(f"cannot move a candidate from '{from_stage}' to '{to_stage}'")
    await recruiting_store.set_stage(session_id, from_stage, to_stage, actor, note)
    await webhooks.emit_safely(
        row["owner_subject"],
        "candidate.stage_changed",
        {
            **webhooks.session_payload(row),
            "pipeline_stage": to_stage,
            "previous_stage": from_stage,
            "changed_by": "system" if system else "recruiter",
        },
    )
    return to_stage


__all__ = ["TRANSITIONS", "StageError", "change_stage", "current_stage"]
