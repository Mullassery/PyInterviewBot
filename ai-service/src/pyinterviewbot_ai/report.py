"""Evidence-linked assessment report.

The report intentionally does not produce a hire/no-hire recommendation. It
maps rubric nodes to persisted transcript turns, labels evidence strength,
separates transcript quotes from model-written notes, and surfaces uncertainty
plus human review state.
"""

from __future__ import annotations

from collections import Counter
from uuid import UUID

from .models import (
    CodingResultSummary,
    EvidenceCitation,
    EvidenceRecord,
    IntegritySummary,
    MeetingSource,
    NodeAssessment,
    ObservedInterview,
    PrioritySetting,
    QuestionScore,
    RedFlag,
    ReviewCorrection,
    SessionReport,
    TranscriptSegment,
    TurnAction,
)
from .providers.base import EvidenceNodeSpec
from .scoring import verify_quote
from .templates import InterviewTemplate

_STRENGTH = {"confirmed": 3, "weak": 1, "contradicted": 0}
_DEFAULT_WEIGHT = {"must_have": 3, "important": 2, "nice_to_have": 1}
_PRIORITY_STATUS = {
    "confirmed": "met",
    "weak": "partial",
    "contradicted": "not_demonstrated",
    "not_addressed": "not_demonstrated",
}


def _priority_for(
    node: str, priorities: dict[str, PrioritySetting]
) -> tuple[str, int]:
    setting = priorities.get(node)
    if setting is None:
        return "important", 2
    return setting.priority, setting.weight or _DEFAULT_WEIGHT[setting.priority]


def _quote_for_turn(
    transcript: list[TranscriptSegment], turn_number: int
) -> str:
    for segment in transcript:
        if segment.turn_number == turn_number and segment.speaker == "candidate":
            return segment.text[:500]
    return ""


def _question_for_turn(
    transcript: list[TranscriptSegment], answer_turn: int
) -> str:
    """Return the interviewer text that a candidate answer on ``answer_turn`` answered."""
    asked = [
        segment.text
        for segment in transcript
        if segment.turn_number == answer_turn - 1 and segment.speaker in ("ai", "interviewer")
    ]
    return " ".join(asked)[:500]


def _uncertainty_for(
    status: str, citations: list[EvidenceCitation], confidence: str | None = None
) -> str:
    if status == "not_addressed" or not citations:
        return "high"
    if status == "confirmed":
        return "medium" if confidence == "low" else "low"
    return "high"


def _missing_information(records: list[EvidenceRecord]) -> list[str]:
    seen: list[str] = []
    for record in reversed(records):
        text = record.missing.strip()
        if text and text not in seen:
            seen.append(text)
    return seen[:3]


def _citation_quote(record: EvidenceRecord, transcript: list[TranscriptSegment]) -> str:
    """Return the checked span the grader cited, else the whole answer."""
    if record.graded_by == "code_tests":
        return record.note
    if record.quote_verified and record.quote:
        return record.quote
    return _quote_for_turn(transcript, record.turn_number)


def _meeting_source(
    record: EvidenceRecord, observed: ObservedInterview | None
) -> MeetingSource | None:
    """Return the utterance that contains the quote, else the span of the whole answer."""
    spoken = observed.sources.get(record.turn_number) if observed else None
    if not spoken or record.graded_by == "code_tests":
        return None
    if record.quote_verified and record.quote:
        for source in spoken:
            if verify_quote(record.quote, source.text):
                return source
    # An answer can run from one transcript into the next. Offsets restart
    # there, so the span covers the part in the first one.
    first = spoken[0]
    same = [source for source in spoken if source.transcript_id == first.transcript_id]
    return first.model_copy(
        update={
            "end_ms": max(source.end_ms for source in same),
            "speaker_confidence": (
                "medium"
                if any(source.speaker_confidence != "high" for source in spoken)
                else "high"
            ),
        }
    )


_UNAVAILABLE = {
    "permission_denied": "The meeting provider refused access to the transcript.",
    "transcripts_disabled": "Transcript access is turned off in the meeting tenant.",
    "speaker_attribution_disabled": (
        "The meeting tenant hides speaker names, so answers cannot be attributed or graded."
    ),
    "not_found": "The meeting has no transcript.",
    "empty": "The meeting transcript contains no speech.",
    "consent_missing": "The candidate's consent is not recorded, so no transcript was fetched.",
    "consent_declined": "The candidate declined consent. Transcript data was removed.",
    "meeting_cancelled": "The meeting was cancelled.",
    "processing_failed": "The meeting transcript could not be read.",
}
_ISSUES = {
    "starts_late": ("medium", "Part of the meeting before or between transcripts is missing."),
    "ends_early": ("medium", "The transcript stops before the meeting ended."),
    "malformed_cues": ("medium", "Some transcript entries could not be read and are missing."),
    "coverage_unverified": (
        "low",
        "No attendance data was available, so missing parts cannot be ruled out.",
    ),
}


def _observed_red_flags(
    observed: ObservedInterview,
    transcript: list[TranscriptSegment],
    reviews: list[ReviewCorrection],
) -> list[RedFlag]:
    found: list[tuple[str, str, str]] = []
    if observed.reason:
        found.append(("transcript_unavailable", "high", _UNAVAILABLE[observed.reason]))
    elif observed.status == "awaiting_transcript":
        found.append(("transcript_pending", "low", "No meeting transcript has arrived yet."))
    if observed.status == "scoring":
        found.append(("scoring_in_progress", "low", "Some answers have not been graded yet."))
    found.extend(
        (f"transcript_{issue}", *_ISSUES[issue]) for issue in observed.issues if issue in _ISSUES
    )
    if observed.unattributed_segments:
        found.append(
            (
                "speakers_unidentified",
                "medium",
                f"{observed.unattributed_segments} transcript entries have no identified "
                "speaker and were not graded. Identify the speaker to include them.",
            )
        )
    if any(
        source.speaker_confidence == "medium"
        for spoken in observed.sources.values()
        for source in spoken
    ):
        found.append(
            (
                "candidate_matched_by_name",
                "medium",
                "Answers were attributed to the candidate by display name only. "
                "Check that the right person was speaking.",
            )
        )
    if transcript and not observed.sources:
        found.append(
            ("no_candidate_speech", "high", "No speech was attributed to the candidate.")
        )
    if any(review.created_at < observed.updated_at for review in reviews):
        found.append(
            (
                "evidence_changed_after_review",
                "high",
                "The transcript or its speakers changed after a review. Review it again.",
            )
        )
    return [
        RedFlag(code=code, severity=severity, message=message, source="session")
        for code, severity, message in found
    ]


def _citation_check(evidence: list[EvidenceRecord]) -> dict[str, int]:
    graded = [r for r in evidence if r.graded_by != "code_tests"]
    return {
        "verified_spans": sum(1 for r in graded if r.quote_verified is True),
        "quotes_not_in_answer": sum(1 for r in graded if r.quote_verified is False),
        "whole_answer_only": sum(1 for r in graded if r.quote_verified is None),
    }


def _assess_node(
    node: EvidenceNodeSpec,
    transcript: list[TranscriptSegment],
    evidence: list[EvidenceRecord],
    reviews: list[ReviewCorrection],
    priority_map: dict[str, PrioritySetting],
    observed: ObservedInterview | None = None,
) -> NodeAssessment:
    records = [record for record in evidence if record.node == node.id]
    latest = records[-1] if records else None
    status = latest.status if latest else "not_addressed"
    node_reviews = [review for review in reviews if review.node == node.id]
    latest_decision = node_reviews[-1].decision if node_reviews else None
    citations = [
        EvidenceCitation(
            node=record.node,
            status=record.status,
            transcript_turn=record.turn_number,
            question=_question_for_turn(transcript, record.turn_number),
            quote=_citation_quote(record, transcript),
            quote_verified=record.quote_verified,
            note_is_model_inference=record.graded_by != "code_tests",
            note=record.note,
            human_decision=latest_decision,
            score=record.score,
            confidence=record.confidence,
            missing=record.missing,
            graded_by=record.graded_by,
            meeting_source=_meeting_source(record, observed),
        )
        for record in records
    ]
    priority, priority_weight = _priority_for(node.id, priority_map)
    return NodeAssessment(
        node=node.id,
        description=node.description,
        status=status,
        evidence_strength=_STRENGTH.get(status),
        uncertainty=_uncertainty_for(
            status, citations, latest.confidence if latest else None
        ),
        score=latest.score if latest else None,
        confidence=latest.confidence if latest else None,
        missing_information=_missing_information(records),
        priority=priority,
        priority_weight=priority_weight,
        priority_status=_PRIORITY_STATUS.get(status, "not_demonstrated"),
        citations=citations,
        human_review=node_reviews,
    )


def _node_red_flags(item: NodeAssessment) -> list[RedFlag]:
    latest_citation = item.citations[-1] if item.citations else None
    turn = latest_citation.transcript_turn if latest_citation else None
    quote = latest_citation.quote if latest_citation else ""
    if item.status == "contradicted":
        return [
            RedFlag(
                code="contradicted_evidence",
                severity="high",
                node=item.node,
                message="Candidate evidence conflicts with an earlier statement.",
                evidence_turn=turn,
                quote=quote,
            )
        ]
    if item.priority == "must_have" and item.status == "not_addressed":
        return [
            RedFlag(
                code="must_have_evidence_missing",
                severity="high",
                node=item.node,
                message="A must-have rubric criterion has no observed evidence.",
                evidence_turn=turn,
                quote=quote,
            )
        ]
    if item.priority == "must_have" and item.status == "weak":
        return [
            RedFlag(
                code="must_have_evidence_weak",
                severity="medium",
                node=item.node,
                message="A must-have criterion only has vague or generic evidence.",
                evidence_turn=turn,
                quote=quote,
            )
        ]
    if item.priority == "important" and item.status == "not_addressed":
        return [
            RedFlag(
                code="evidence_missing",
                severity="medium",
                node=item.node,
                message="An important rubric criterion has no observed evidence.",
                evidence_turn=turn,
                quote=quote,
            )
        ]
    return []


def _review_red_flags(item: NodeAssessment) -> list[RedFlag]:
    latest_citation = item.citations[-1] if item.citations else None
    turn = latest_citation.transcript_turn if latest_citation else None
    quote = latest_citation.quote if latest_citation else ""
    flags: list[RedFlag] = []
    for review in item.human_review:
        if review.decision == "reject":
            flags.append(
                RedFlag(
                    code="human_rejected_evidence",
                    severity="high",
                    node=item.node,
                    message="A human reviewer rejected this evidence.",
                    evidence_turn=turn,
                    quote=quote,
                    source="human_review",
                )
            )
        elif review.decision == "needs_more_evidence":
            flags.append(
                RedFlag(
                    code="human_requested_more_evidence",
                    severity="medium",
                    node=item.node,
                    message="A human reviewer requested more evidence.",
                    evidence_turn=turn,
                    quote=quote,
                    source="human_review",
                )
            )
    return flags


def _build_red_flags(
    assessments: list[NodeAssessment],
    transcript: list[TranscriptSegment],
    is_complete: bool | None,
    turn_actions: list[TurnAction] | None = None,
    resume_claim_source: str | None = None,
) -> list[RedFlag]:
    red_flags = [
        flag
        for item in assessments
        for flag in (_node_red_flags(item) + _review_red_flags(item))
    ]
    for action in turn_actions or []:
        if action.scoring_error:
            red_flags.append(
                RedFlag(
                    code="answer_not_scored",
                    severity="medium",
                    message="The independent grader failed on this answer; it was not scored.",
                    evidence_turn=action.turn_number,
                    quote=_quote_for_turn(transcript, action.turn_number),
                    source="session",
                )
            )
    if resume_claim_source == "demo_seed":
        red_flags.append(
            RedFlag(
                code="demo_resume_claim",
                severity="low",
                message=(
                    "The opening question referenced a built-in demo claim, not this "
                    "candidate's resume."
                ),
                source="session",
            )
        )
    if not transcript:
        red_flags.append(
            RedFlag(
                code="no_candidate_evidence",
                severity="high",
                message="No transcript evidence is available for this session.",
                source="session",
            )
        )
    if is_complete is False and transcript:
        red_flags.append(
            RedFlag(
                code="interview_incomplete",
                severity="low",
                message="The interview has not completed; findings are provisional.",
                source="session",
            )
        )
    return red_flags


def _question_scores(
    transcript: list[TranscriptSegment],
    evidence: list[EvidenceRecord],
    turn_actions: list[TurnAction],
    observed: bool = False,
) -> list[QuestionScore]:
    actions = {action.turn_number: action for action in turn_actions}
    rows: list[QuestionScore] = []
    for segment in transcript:
        if segment.speaker != "candidate":
            continue
        answer_turn = segment.turn_number
        question_action = actions.get(answer_turn - 1)
        answer_action = actions.get(answer_turn)
        rows.append(
            QuestionScore(
                question_turn=answer_turn - 1,
                answer_turn=answer_turn,
                question=_question_for_turn(transcript, answer_turn),
                answer_excerpt=segment.text[:280],
                action=question_action.applied_action if question_action else None,
                follow_up_of=question_action.parent_turn if question_action else None,
                node_scores={
                    record.node: record.score
                    for record in evidence
                    if record.turn_number == answer_turn
                },
                scored=(
                    not answer_action.scoring_error if answer_action else not observed
                ),
            )
        )
    return rows


def _priority_gaps(assessments: list[NodeAssessment]) -> list[str]:
    return [
        f"{item.node} ({item.priority}) is {item.priority_status}"
        for item in assessments
        if item.priority_status != "met"
    ]


def _overall_uncertainty(
    coverage: float,
    contradictions: int,
    high_count: int,
    total: int,
) -> str:
    if coverage == 1.0 and contradictions == 0 and high_count == 0:
        return "low"
    if coverage < 0.5 or contradictions > 0 or high_count > total / 2:
        return "high"
    return "medium"


def build_report(
    session_id: UUID,
    template: InterviewTemplate,
    transcript: list[TranscriptSegment],
    evidence: list[EvidenceRecord],
    reviews: list[ReviewCorrection] | None = None,
    priorities: list[PrioritySetting] | None = None,
    is_complete: bool | None = None,
    turn_actions: list[TurnAction] | None = None,
    resume_claim_source: str | None = None,
    coding_results: list[CodingResultSummary] | None = None,
    integrity: IntegritySummary | None = None,
    pipeline_stage: str | None = None,
    observed: ObservedInterview | None = None,
) -> SessionReport:
    reviews = reviews or []
    turn_actions = turn_actions or []
    priority_map = {item.node: item for item in (priorities or [])}
    assessments = [
        _assess_node(node, transcript, evidence, reviews, priority_map, observed)
        for node in template.nodes
    ]

    total = len(assessments) or 1
    addressed = sum(1 for item in assessments if item.status != "not_addressed")
    coverage = addressed / total
    contradictions = sum(1 for item in assessments if item.status == "contradicted")
    high_count = sum(1 for item in assessments if item.uncertainty == "high")
    total_weight = sum(item.priority_weight for item in assessments) or 1
    addressed_weight = sum(
        item.priority_weight
        for item in assessments
        if item.status != "not_addressed"
    )
    weighted_coverage = round(addressed_weight / total_weight, 3)
    red_flags = _build_red_flags(
        assessments, transcript, is_complete, turn_actions, resume_claim_source
    )
    if observed is not None:
        red_flags.extend(_observed_red_flags(observed, transcript, reviews))
    grading_methods = Counter(record.graded_by or "unrecorded" for record in evidence)
    for record in evidence:
        if record.quote_verified is False:
            red_flags.append(
                RedFlag(
                    code="grader_quote_not_in_answer",
                    severity="medium",
                    node=record.node,
                    message=(
                        "The grader justified this score with words the candidate did not say; "
                        "the score is marked low confidence. Re-read the answer before relying "
                        "on it."
                    ),
                    evidence_turn=record.turn_number,
                    quote=_quote_for_turn(transcript, record.turn_number),
                    source="evidence",
                )
            )
    if integrity is not None:
        red_flags.extend(
            RedFlag(
                code=f"integrity_{signal.code}",
                severity=signal.severity,
                message=signal.message,
                evidence_turn=(
                    signal.evidence.get("turn")
                    if isinstance(signal.evidence.get("turn"), int)
                    else None
                ),
                source="integrity",
            )
            for signal in integrity.signals
        )
    for result in coding_results or []:
        if result.attempts == 0:
            red_flags.append(
                RedFlag(
                    code="coding_task_not_attempted",
                    severity="low",
                    node=result.node,
                    message=f"The coding task '{result.title}' was not attempted.",
                    source="assessment",
                )
            )

    return SessionReport(
        session_id=session_id,
        template_id=template.id,
        competency=template.competency,
        node_assessments=assessments,
        evidence_coverage=round(coverage, 3),
        priority_weighted_coverage=weighted_coverage,
        priority_gaps=_priority_gaps(assessments),
        red_flags=red_flags,
        red_flag_count=len(red_flags),
        contradictions=contradictions,
        overall_uncertainty=_overall_uncertainty(
            coverage, contradictions, high_count, total
        ),
        question_scores=_question_scores(
            transcript, evidence, turn_actions, observed is not None
        ),
        grading_methods=dict(grading_methods),
        citation_check=_citation_check(evidence),
        resume_claim_source=resume_claim_source,
        coding_results=coding_results or [],
        integrity=integrity,
        pipeline_stage=pipeline_stage,
        observed=observed,
        limitations=[
            "Evidence strength is a rubric label, not a hiring recommendation.",
            (
                "Scores (0-4) come from anchored rubric descriptions; an independent grader "
                "assigns them separately from the interviewer, and low-confidence scores need "
                "human checking."
            ),
            (
                "Model-written notes are inference; transcript quotes are the observed evidence. "
                "A quote marked verified is the exact span the grader cited, checked word for "
                "word against the answer."
            ),
            (
                "Accent, vocal attractiveness, emotion, personality, protected characteristics, "
                "and unrelated communication style are not evaluated."
            ),
            (
                "Interview-flow audio is not persisted by this deployment; reports are "
                "transcript-based. The native studio recording API is explicit and in-memory."
            ),
            "Red flags are evidence/process signals, not findings of dishonesty or unsuitability.",
            (
                "Coding scores reflect automated test results only; code quality, readability "
                "and approach need a reviewer to read the stored submission."
            ),
            "A human reviewer must confirm or reject evidence before any employment decision.",
            *(
                [
                    (
                        "People held this interview. Quotes come from the meeting provider's "
                        "automatic transcript, which can mishear words and speakers."
                    )
                ]
                if observed is not None
                else []
            ),
        ],
    )


__all__ = ["build_report"]
