"""Turn-policy execution: act on the interviewer's ``next_action``.

The model proposes an action (probe, clarify, challenge, move_on, simulate,
conclude) and a question. This module decides what actually happens, so
sequencing stays deterministic and auditable:

- ``conclude`` (or ``is_complete``) ends the interview.
- ``probe`` / ``clarify`` / ``challenge`` are follow-ups on the current
  question thread. Consecutive follow-ups are capped
  (``PYINTERVIEWBOT_MAX_FOLLOW_UPS``, default 2); past the cap the governor
  moves to the next unasked bank question, or concludes if none remain.
- ``move_on`` / ``simulate`` start a new thread.
- A question identical to one already asked is replaced by the next unasked
  bank question.

Every override is recorded with a reason so reports can show it.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from .models import TurnAction

FOLLOW_UP_ACTIONS = frozenset({"probe", "clarify", "challenge"})
NEW_THREAD_ACTIONS = frozenset({"move_on", "simulate"})
DEFAULT_MAX_FOLLOW_UPS = 2


def max_follow_ups() -> int:
    raw = os.environ.get("PYINTERVIEWBOT_MAX_FOLLOW_UPS")
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            pass
    return DEFAULT_MAX_FOLLOW_UPS


@dataclass(frozen=True)
class GovernedTurn:
    action: str
    question: str
    is_complete: bool
    parent_turn: int | None
    reason: str | None


def _fingerprint(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _next_unasked(bank: Iterable[str], asked: set[str]) -> str | None:
    for candidate in bank:
        if _fingerprint(candidate) not in asked:
            return candidate
    return None


def consecutive_follow_ups(prior: Sequence[TurnAction]) -> int:
    count = 0
    for action in reversed(prior):
        if action.applied_action not in FOLLOW_UP_ACTIONS:
            break
        count += 1
    return count


def govern(
    *,
    requested: str,
    model_complete: bool,
    question: str,
    turn_number: int,
    prior_actions: Sequence[TurnAction],
    asked_questions: Iterable[str],
    question_bank: Sequence[str],
    force_conclude: bool,
    closing_remark: str,
) -> GovernedTurn:
    asked = {_fingerprint(text) for text in asked_questions}

    if force_conclude:
        reason = None if requested == "conclude" else "max_turns_reached"
        return GovernedTurn("conclude", question, True, None, reason)
    if requested == "conclude" or model_complete:
        reason = None if requested == "conclude" and model_complete else "completion_signal"
        return GovernedTurn("conclude", question, True, None, reason)

    last = prior_actions[-1] if prior_actions else None

    if requested in FOLLOW_UP_ACTIONS:
        if consecutive_follow_ups(prior_actions) >= max_follow_ups():
            replacement = _next_unasked(question_bank, asked)
            if replacement is None:
                return GovernedTurn(
                    "conclude", closing_remark, True, None, "follow_up_cap_bank_exhausted"
                )
            return GovernedTurn("move_on", replacement, False, None, "follow_up_cap")
        if last is None:
            parent = turn_number - 1
        elif last.applied_action in FOLLOW_UP_ACTIONS and last.parent_turn is not None:
            parent = last.parent_turn
        else:
            parent = last.turn_number
        action, parent_turn = requested, parent
    else:
        action = requested if requested in NEW_THREAD_ACTIONS else "probe"
        parent_turn = None

    if _fingerprint(question) in asked:
        replacement = _next_unasked(question_bank, asked)
        if replacement is not None:
            return GovernedTurn("move_on", replacement, False, None, "duplicate_question")
        return GovernedTurn(
            "conclude", closing_remark, True, None, "duplicate_question_bank_exhausted"
        )

    reason = None if action == requested else "unknown_action"
    return GovernedTurn(action, question, False, parent_turn, reason)


__all__ = [
    "DEFAULT_MAX_FOLLOW_UPS",
    "FOLLOW_UP_ACTIONS",
    "GovernedTurn",
    "consecutive_follow_ups",
    "govern",
    "max_follow_ups",
]
