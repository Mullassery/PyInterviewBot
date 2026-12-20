"""The interview agent: adaptive question generation + evidence extraction.

Business logic lives here: templates, sequencing, evidence ownership, turn
limits, and completion. Providers only convert speech or return structured
decisions.
"""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
from dataclasses import dataclass
from uuid import UUID, uuid4

from . import db, pipeline, scoring, turn_policy, webhooks
from . import workflow_routing as routing
from .auth import hash_session_token
from .compliance import (
    SAFE_FALLBACK_QUESTIONS,
    CompliancePolicy,
    check_question,
    load_policy,
)
from .evidence import EvidenceGraphState
from .models import TurnAction, TurnResponse
from .providers import EvidenceNodeSpec, TurnContext, get_language_model
from .resume import claim_for_session
from .templates import (
    DEFAULT_TEMPLATE_ID,
    RAG_SYSTEM_PROMPT,
    InterviewTemplate,
    get_template,
)

SYSTEM_PROMPT = RAG_SYSTEM_PROMPT
DEFAULT_MAX_TURNS = 6

FALLBACK_CLOSING_REMARK = (
    "That's a great place to stop — thank you for walking me through all of that in such detail."
)
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SessionStartResult:
    """The identity and pinned routing metadata for a new interview session."""

    session_id: UUID
    question_text: str
    template_id: str
    session_token: str
    workflow_id: UUID | None
    workflow_version: int | None
    workflow_deployment_id: str | None
    candidate_token: str | None = None


def _safe_question(
    text: str,
    template: InterviewTemplate,
    history: list[tuple[str, str]],
    is_complete: bool,
    policy: CompliancePolicy,
) -> str:
    decision = check_question(text, policy)
    if decision.allowed:
        return text
    logger.warning(
        "blocked non-compliant candidate question; categories=%s",
        ",".join(decision.categories),
    )
    if is_complete:
        return FALLBACK_CLOSING_REMARK
    asked = {content for speaker, content in history if speaker == "ai"}
    for candidate in (*template.question_bank, *SAFE_FALLBACK_QUESTIONS):
        if candidate not in asked and check_question(candidate, policy).allowed:
            return candidate
    return SAFE_FALLBACK_QUESTIONS[0]


def _max_turns(template: InterviewTemplate) -> int:
    raw = os.environ.get("PYINTERVIEWBOT_MAX_TURNS")
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    return template.max_turns or DEFAULT_MAX_TURNS


def _opening_prompt(claim_text: str, template: InterviewTemplate) -> str:
    if not claim_text:
        return (
            f"This is the very first turn for a {template.role} interview focused on "
            f"{template.description}. No resume claim is available, so do not reference one. "
            "Open warmly and ask the candidate to walk you through recent work they personally "
            "owned that is most relevant to this area. Leave evidence_updates empty and "
            "is_complete false."
        )
    if template.id == DEFAULT_TEMPLATE_ID:
        return (
            f'The candidate\'s resume includes this claim: "{claim_text}"\n\n'
            "This is the very first turn. Open the interview by warmly referencing this claim and "
            "asking them to walk you through the architecture. Leave evidence_updates empty and "
            "is_complete false."
        )
    return (
        f'The candidate\'s resume includes this claim: "{claim_text}"\n\n'
        f"This is the very first turn for a {template.role} interview focused on "
        f"{template.description}. Open by warmly referencing the claim and asking the candidate "
        "to walk you through the work they personally owned. Leave evidence_updates empty and "
        "is_complete false."
    )


NEXT_ACTION_GUIDE = (
    "Choose next_action deliberately:\n"
    "- probe: go deeper on the same topic because the answer lacked specifics.\n"
    "- clarify: the answer was ambiguous; ask what they meant.\n"
    "- challenge: test a claim with a scenario or counter-point.\n"
    "- move_on: this topic has enough evidence; ask about a different rubric area.\n"
    "- simulate: pose a realistic job scenario for a rubric area not yet covered.\n"
    "- conclude: every rubric area has evidence or time is up; close warmly.\n"
    "Follow-ups on one topic are capped, so move on once a topic is clearly covered."
)

SEPARATE_SCORING_NOTE = (
    "An independent evaluator grades answers; leave evidence_updates empty and focus only "
    "on choosing next_action and the next question."
)


def _turn_prompt(
    claim_text: str,
    graph: EvidenceGraphState,
    history: list[tuple[str, str]],
    latest_answer: str,
    force_conclude: bool,
    separate_scoring: bool = False,
) -> str:
    transcript = "\n".join(
        f"{'Interviewer' if s == 'ai' else 'Candidate'}: {t}" for s, t in history
    )
    closing_instruction = (
        "\n\nThis is the FINAL turn regardless of evidence coverage — the interview time is up. "
        "question_text must NOT be a question — it must be 1-2 warm closing sentences thanking the "
        "candidate and telling them the interview is complete. question_text must not be empty. "
        "Set is_complete to true."
        if force_conclude
        else ""
    )
    claim_line = (
        f'Resume claim under discussion: "{claim_text}"'
        if claim_text
        else "No resume claim is available; ground questions in what the candidate has said."
    )
    task = (
        SEPARATE_SCORING_NOTE
        if separate_scoring
        else "Decide evidence_updates from that answer, then produce your next question per the "
        "rules."
    )
    return (
        f"{claim_line}\n\n"
        f"Evidence gathered so far:\n{graph.summary_for_prompt()}\n\n"
        f"Conversation so far:\n{transcript}\n\n"
        f"Candidate's latest answer: \"{latest_answer}\"\n\n"
        f"{task}\n\n{NEXT_ACTION_GUIDE}"
        f"{closing_instruction}"
    )


def _node_specs(template: InterviewTemplate) -> dict[str, str]:
    return {node.id: node.description for node in template.nodes}


def _evidence_nodes(template: InterviewTemplate) -> tuple[EvidenceNodeSpec, ...]:
    return template.nodes


def _context(
    template: InterviewTemplate,
    graph: EvidenceGraphState,
    history: list[tuple[str, str]],
    latest_answer: str,
    turn_number: int,
    force_conclude: bool,
) -> TurnContext:
    return TurnContext(
        template_id=template.id,
        competency=template.competency,
        evidence_nodes=_evidence_nodes(template),
        evidence_statuses=graph.statuses(),
        question_bank=template.question_bank,
        turn_number=turn_number,
        max_turns=_max_turns(template),
        force_conclude=force_conclude,
        latest_answer=latest_answer,
        history=tuple(history),
    )


async def _load_graph(session_id: UUID, template: InterviewTemplate) -> EvidenceGraphState:
    graph = EvidenceGraphState(node_specs=_node_specs(template))
    for record in await db.get_evidence(session_id):
        graph.apply(record.node, record.status, record.note)
    return graph


async def _open_interview(
    session_id: UUID, template: InterviewTemplate, claim_text: str, owner_subject: str
) -> str:
    """Ask the first question."""
    graph = EvidenceGraphState(node_specs=_node_specs(template))
    planner = get_language_model()
    decision = await planner.decide(
        template.system_prompt,
        _opening_prompt(claim_text, template),
        _context(template, graph, [], "", 0, False),
    )

    opening = _safe_question(
        decision.question_text,
        template,
        [],
        False,
        await load_policy(owner_subject),
    )
    await db.append_transcript(session_id, 0, "ai", opening)
    await db.record_turn_action(
        session_id, TurnAction(turn_number=0, requested_action="open", applied_action="open")
    )
    await db.set_turn_count(session_id, 0)
    return opening


async def start_session(
    template_id: str | None = None,
    workflow_id: UUID | None = None,
    *,
    owner_subject: str,
    allow_cross_tenant: bool = False,
    source: str = "api",
    resume_text: str | None = None,
    resume_claim: str | None = None,
    allow_demo_seed: bool = True,
    observed: bool = False,
    candidate_name: str | None = None,
) -> SessionStartResult:
    route = None
    if workflow_id is not None:
        try:
            route = await routing.resolve_workflow_route(
                workflow_id,
                tenant_subject=owner_subject,
                allow_cross_tenant=allow_cross_tenant,
            )
        except routing.WorkflowRoutingError as exc:
            if exc.reason == "workflow_not_owned":
                try:
                    await db.record_ai_audit(
                        action="session.start",
                        actor_subject=owner_subject,
                        tenant_subject=owner_subject,
                        target_type="workflow",
                        target_id=str(workflow_id),
                        outcome="denied",
                        details={"source": source, "reason": exc.reason},
                    )
                except Exception:
                    logger.exception("failed to audit denied session start")
            raise
    template = route.template if route is not None else get_template(template_id)
    session_id = uuid4()
    claim, claim_source = claim_for_session(
        template.competency,
        resume_claim=resume_claim,
        resume_text=resume_text,
        allow_demo_seed=allow_demo_seed and not observed,
    )
    session_token = secrets.token_urlsafe(32)
    candidate_token = secrets.token_urlsafe(32)
    await db.create_session(
        session_id,
        claim,
        template.id,
        token_hash=hash_session_token(session_token),
        workflow_id=str(route.workflow_id) if route is not None else None,
        workflow_version=route.version if route is not None else None,
        workflow_content_hash=route.content_hash if route is not None else None,
        workflow_deployment_id=route.deployment_id if route is not None else None,
        template_snapshot_json=(
            route.template_snapshot_json if route is not None else None
        ),
        owner_subject=owner_subject,
        audit_source=source,
        resume_claim_source=claim_source,
        candidate_token_hash=hash_session_token(candidate_token),
    )
    if route is not None:
        logger.info(
            "routed session to workflow workflow_id=%s version=%s "
            "content_hash=%s deployment_id=%s",
            route.workflow_id,
            route.version,
            route.content_hash,
            route.deployment_id,
        )

    if observed:
        from . import observed as observed_interviews

        opening = ""
        await observed_interviews.create(session_id, candidate_name)
    else:
        opening = await _open_interview(session_id, template, claim.text, owner_subject)
    row = await db.get_session_row(session_id)
    if row is not None:
        await webhooks.emit_safely(
            owner_subject, "session.started", webhooks.session_payload(row, source=source)
        )

    return SessionStartResult(
        session_id=session_id,
        question_text=opening,
        template_id=template.id,
        session_token=session_token,
        workflow_id=route.workflow_id if route is not None else None,
        workflow_version=route.version if route is not None else None,
        workflow_deployment_id=route.deployment_id if route is not None else None,
        candidate_token=candidate_token,
    )


async def on_complete(session_id: UUID) -> None:
    row = await db.get_session_row(session_id)
    if row is None:
        return
    try:
        await pipeline.change_stage(session_id, row, "completed", actor="system", system=True)
    except pipeline.StageError:
        logger.info("session %s completed from stage %s", session_id, row["pipeline_stage"])
    row = await db.get_session_row(session_id)
    await webhooks.emit_safely(
        row["owner_subject"], "session.completed", webhooks.session_payload(row)
    )


async def take_turn(session_id: UUID, transcript: str) -> TurnResponse:
    row = await db.get_session_row(session_id)
    if row is None:
        raise ValueError(f"unknown session {session_id}")

    template = routing.session_template(row)
    turn_number = row["turn_count"] + 1
    claim_text = row["resume_claim"]

    await db.append_transcript(session_id, turn_number, "candidate", transcript)

    graph = await _load_graph(session_id, template)
    history = [
        (s.speaker, s.text)
        for s in await db.get_transcript(session_id)
        if s.turn_number < turn_number
    ]

    force_conclude = turn_number >= _max_turns(template)
    mode = scoring.scoring_mode()
    separate = mode == "separate"
    last_question = next((t for s, t in reversed(history) if s == "ai"), "")
    earlier_answers = [t for s, t in history if s == "candidate"]

    planner = get_language_model()
    interviewer_call = planner.decide(
        template.system_prompt,
        _turn_prompt(claim_text, graph, history, transcript, force_conclude, separate),
        _context(
            template,
            graph,
            history,
            transcript,
            turn_number,
            force_conclude,
        ),
    )
    if separate:
        # The grader never sees the candidate's name: it is removed from the
        # answers wherever it appears (see scoring.redact_identity).
        metadata = await db.get_interview_metadata(session_id) or {}
        candidate_names = tuple(n for n in [metadata.get("candidate_name")] if n)
        decision, outcome = await asyncio.gather(
            interviewer_call,
            scoring.score_answer(
                template,
                graph,
                question=last_question,
                answer=transcript,
                earlier_answers=earlier_answers,
                turn_number=turn_number,
                candidate_names=candidate_names,
            ),
        )
    else:
        decision = await interviewer_call
        outcome = scoring.ScoringOutcome(
            updates=scoring.normalize_updates(
                decision.evidence_updates,
                {node.id for node in template.nodes},
                graded_by="interviewer_inline",
                grader_model=planner.capabilities().name,
                answer=transcript,
            )
        )

    for scored in outcome.updates:
        update = scored.update
        graph.apply(update.node, update.status, update.note)
        await db.record_evidence(
            session_id,
            update.node,
            update.status,
            update.note,
            turn_number,
            competency=template.competency,
            score=update.score,
            confidence=update.confidence,
            missing=update.missing,
            graded_by=scored.graded_by,
            grader_model=scored.grader_model,
            quote=update.quote,
            quote_verified=scored.quote_verified,
        )

    proposed = decision.question_text.strip()
    if not proposed:
        proposed = (
            FALLBACK_CLOSING_REMARK
            if decision.is_complete or force_conclude
            else "Could you tell me a bit more about that?"
        )
    governed = turn_policy.govern(
        requested=decision.next_action,
        model_complete=decision.is_complete,
        question=proposed,
        turn_number=turn_number,
        prior_actions=await db.get_turn_actions(session_id),
        asked_questions=[t for s, t in history if s == "ai"],
        question_bank=template.question_bank,
        force_conclude=force_conclude,
        closing_remark=FALLBACK_CLOSING_REMARK,
    )
    is_complete = governed.is_complete

    ai_text = _safe_question(
        governed.question,
        template,
        history,
        is_complete,
        await load_policy(row["owner_subject"]),
    )
    await db.append_transcript(session_id, turn_number, "ai", ai_text)
    await db.record_turn_action(
        session_id,
        TurnAction(
            turn_number=turn_number,
            requested_action=decision.next_action,
            applied_action=governed.action,
            parent_turn=governed.parent_turn,
            governed_reason=governed.reason,
            scoring_error=outcome.error,
        ),
    )
    await db.set_turn_count(session_id, turn_number)

    if is_complete:
        await db.mark_complete(session_id)
        await on_complete(session_id)

    return TurnResponse(ai_text=ai_text, is_complete=is_complete)
