"""Independent answer scoring, separated from the interviewer.

The interviewer decides what to ask next. This module decides how well an
answer meets the template's fixed rubric, in its own model call with its own
prompt, so the interviewer cannot improvise evaluation criteria mid-interview.

Modes (``PYINTERVIEWBOT_SCORING_MODE``):

- ``separate`` (default): a dedicated scoring call per answer, run
  concurrently with the interviewer call so voice latency does not double.
- ``inline``: legacy single-call behaviour; the interviewer's own
  ``evidence_updates`` are recorded and labelled ``interviewer_inline``.

Unknown modes fail closed with a clear error.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from .evidence import EvidenceGraphState
from .models import MAX_RUBRIC_SCORE, EvidenceUpdate
from .providers import TurnContext, get_language_model
from .templates import InterviewTemplate

logger = logging.getLogger(__name__)

SCORING_MODES = ("separate", "inline")

# Score bands each categorical status may take. A grader that returns a score
# outside its own status band is internally inconsistent: the score is clamped
# into the band and confidence drops to "low" so a reviewer looks at it.
STATUS_SCORE_BANDS: dict[str, tuple[int, int]] = {
    "confirmed": (2, 4),
    "weak": (1, 2),
    "contradicted": (0, 1),
}
DEFAULT_STATUS_SCORE = {"confirmed": 3, "weak": 1, "contradicted": 0}

SCORE_ANCHORS = """Score each node you grade on this anchored 0-4 scale:
- 4: specific, first-hand, credible; names concrete decisions, trade-offs, numbers or outcomes.
- 3: specific and credible, but misses one important dimension of the node.
- 2: relevant but partial; some specifics, mostly general description.
- 1: vague, generic or hand-wavy; could have been said without doing the work.
- 0: contradicts something the candidate said earlier, or is factually incoherent."""


class ScoringConfigError(RuntimeError):
    """Scoring is misconfigured; a deployment error, not a bad request."""


def scoring_mode() -> str:
    raw = os.environ.get("PYINTERVIEWBOT_SCORING_MODE", "separate").strip().lower()
    if raw not in SCORING_MODES:
        raise ScoringConfigError(
            f"unknown PYINTERVIEWBOT_SCORING_MODE '{raw}'; use one of {', '.join(SCORING_MODES)}"
        )
    return raw


@dataclass(frozen=True)
class ScoredUpdate:
    update: EvidenceUpdate
    graded_by: str
    grader_model: str | None
    quote_verified: bool | None = None


@dataclass
class ScoringOutcome:
    updates: list[ScoredUpdate] = field(default_factory=list)
    error: str | None = None


def scorer_system_prompt(template: InterviewTemplate) -> str:
    nodes = "\n".join(f"- {node.id}: {node.description}" for node in template.nodes)
    notes = f"\nAdditional rubric notes: {template.evaluation_notes}" if template.evaluation_notes else ""
    return f"""You are an independent interview evaluator. You do not conduct the interview and
you never speak to the candidate. You grade ONE answer against a fixed rubric.

Role: {template.role}
Competency: {template.competency} ({template.description})
Rubric nodes (grade only these ids):
{nodes}{notes}

{SCORE_ANCHORS}

Rules:
1. Grade only from what the candidate actually said in the answer and earlier statements shown.
   Do not reward or penalize accent, fluency, grammar, confidence of tone, personality, or any
   protected characteristic. Do not guess facts the candidate did not state.
2. Include a node in evidence_updates only if this answer gave real signal on it. Leave other
   nodes out entirely.
   Use "contradicted" only when the answer conflicts with one of the earlier candidate
   statements listed. An evasive answer, a non-answer, or a claim that the situation never
   happened is "weak", not "contradicted".
3. For each node: status ("confirmed", "weak" or "contradicted"), score (0-4), a one-sentence
   note explaining what the candidate said that justifies the score, quote: 5-30 consecutive
   words copied exactly from the candidate answer that best support the score (copy, never
   paraphrase; the quote is checked against the answer), confidence ("high", "medium" or "low")
   that your score is right, and missing: what a stronger answer would have included (empty if
   nothing).
4. Set question_text to "", next_action to "probe", and is_complete to false. Those fields are
   ignored; you are only grading.

Respond only with the structured JSON you've been constrained to produce."""


def scorer_user_prompt(
    question: str,
    answer: str,
    earlier_answers: list[str],
    graph: EvidenceGraphState,
) -> str:
    earlier = "\n".join(f"- {text}" for text in earlier_answers[-6:]) or "- (none)"
    return (
        f"Evidence recorded so far:\n{graph.summary_for_prompt()}\n\n"
        f"Earlier candidate statements (for contradiction checks only):\n{earlier}\n\n"
        f'Question the candidate was asked: "{question}"\n\n'
        f'Candidate answer to grade: "{answer}"\n\n'
        "Grade this answer against the rubric."
    )


# A leading self-introduction ("Hi, I'm Priya Shah.", "My name is Wei.") says
# nothing about competence but can sway a model, so it is removed before
# grading. Measured with ``evaluation --counterfactual``: asking the model to
# ignore names in the prompt made scores *less* stable, so this is done in code.
_SELF_INTRO = re.compile(
    r"""^\s*(?i:(?:hi|hello|hey)(?:\s+there)?[,!.]?\s+)?
        (?i:i['\u2019]?m|i\s+am|my\s+name\s+is|this\s+is)\s+
        (?P<name>[A-Z][\w'\-]*(?:\s+[A-Z][\w'\-]*){0,3})
        \s*[.!,;:-]+\s*""",
    re.VERBOSE,
)
# Capitalized words that follow "I'm" without being a name ("I am Ok.").
_NOT_NAMES = frozenset(
    "ok okay sure glad happy here back done sorry fine afraid not new also still "
    "currently responsible working ready excited honest".split()
)
NAME_PLACEHOLDER = "[candidate]"


def redact_self_introduction(answer: str) -> str:
    """Drop a leading self-introduction; keep the rest of the answer as is."""
    match = _SELF_INTRO.match(answer)
    if match is None or match.group("name").split()[0].lower() in _NOT_NAMES:
        return answer
    stripped = answer[match.end() :]
    return stripped if stripped.strip() else answer


def redact_identity(answer: str, candidate_names: Sequence[str] = ()) -> str:
    """Remove the candidate's name from what the grader sees.

    A leading self-introduction is dropped. Known names (from the interview
    metadata) are replaced wherever they appear as a capitalized whole word,
    so a sign-off or "as Aisha said" does not reach the grader either.
    """
    text = redact_self_introduction(answer)
    tokens = {name.strip() for name in candidate_names if name and name.strip()}
    tokens |= {part for name in tokens for part in name.split() if len(part) > 1}
    for token in sorted(tokens, key=len, reverse=True):
        if token[:1].isupper():
            text = re.sub(rf"(?<![\w'\-]){re.escape(token)}(?![\w'\-])", NAME_PLACEHOLDER, text)
    return text


def _normalize_words(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


def verify_quote(quote: str, answer: str) -> str | None:
    """Return the quote if its words appear, in order and contiguous, in the answer.

    Case, punctuation and spacing are ignored; anything else (paraphrase,
    invented detail, words from another turn) fails.
    """
    words = _normalize_words(quote)
    if not words:
        return None
    return quote.strip() if f" {words} " in f" {_normalize_words(answer)} " else None


def normalize_updates(
    updates: list[EvidenceUpdate],
    valid_nodes: set[str],
    *,
    graded_by: str,
    grader_model: str | None,
    answer: str | None = None,
) -> list[ScoredUpdate]:
    """Filter to rubric nodes and make score/status/confidence consistent.

    When ``answer`` is given, each cited quote is checked against it. A quote
    the candidate did not say is dropped and the score's confidence falls to
    "low", so a reviewer sees that the grader's justification was not grounded.
    """
    scored: list[ScoredUpdate] = []
    seen: set[str] = set()
    for update in updates:
        if update.node not in valid_nodes or update.node in seen:
            continue
        if update.status == "not_addressed":
            continue
        seen.add(update.node)
        low, high = STATUS_SCORE_BANDS[update.status]
        confidence = update.confidence or "medium"
        score = update.score
        if score is None:
            score = DEFAULT_STATUS_SCORE[update.status]
            if update.confidence is None:
                confidence = "low"
        elif not low <= score <= high:
            score = max(low, min(high, score))
            confidence = "low"
        if not update.note.strip():
            confidence = "low"
        quote = update.quote.strip()
        quote_verified: bool | None = None
        if quote and answer is not None:
            checked = verify_quote(quote, answer)
            quote_verified = checked is not None
            if checked is None:
                quote = ""
                confidence = "low"
        scored.append(
            ScoredUpdate(
                update=update.model_copy(
                    update={
                        "score": max(0, min(MAX_RUBRIC_SCORE, score)),
                        "confidence": confidence,
                        "quote": quote,
                    }
                ),
                graded_by=graded_by,
                grader_model=grader_model,
                quote_verified=quote_verified,
            )
        )
    return scored


async def score_answer(
    template: InterviewTemplate,
    graph: EvidenceGraphState,
    *,
    question: str,
    answer: str,
    earlier_answers: list[str],
    turn_number: int,
    candidate_names: Sequence[str] = (),
) -> ScoringOutcome:
    """Run the independent grader. Never raises for provider failures: the
    interview continues and the failure is recorded for the report.
    """
    if not answer.strip():
        return ScoringOutcome()
    model = get_language_model()
    grader_model = model.capabilities().name
    context = TurnContext(
        template_id=template.id,
        competency=template.competency,
        evidence_nodes=template.nodes,
        evidence_statuses=graph.statuses(),
        question_bank=(),
        turn_number=turn_number,
        max_turns=template.max_turns,
        latest_answer=answer,
        purpose="score",
        latest_question=question,
    )
    try:
        decision = await model.decide(
            scorer_system_prompt(template),
            scorer_user_prompt(
                question,
                redact_identity(answer, candidate_names),
                [redact_identity(text, candidate_names) for text in earlier_answers],
                graph,
            ),
            context,
        )
    except Exception as exc:
        logger.warning("independent scoring failed on turn %s: %s", turn_number, exc)
        return ScoringOutcome(error=f"{type(exc).__name__}: {exc}"[:300])
    return ScoringOutcome(
        updates=normalize_updates(
            decision.evidence_updates,
            {node.id for node in template.nodes},
            graded_by="independent_scorer",
            grader_model=grader_model,
            answer=answer,
        )
    )


__all__ = [
    "NAME_PLACEHOLDER",
    "SCORE_ANCHORS",
    "SCORING_MODES",
    "STATUS_SCORE_BANDS",
    "ScoredUpdate",
    "ScoringConfigError",
    "ScoringOutcome",
    "normalize_updates",
    "redact_identity",
    "redact_self_introduction",
    "score_answer",
    "scorer_system_prompt",
    "scorer_user_prompt",
    "scoring_mode",
    "verify_quote",
]
