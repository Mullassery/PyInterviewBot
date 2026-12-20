"""Pydantic schemas: the HTTP contract with the Rust gateway, plus the
structured-output schema the LLM is constrained to when deciding a turn.
"""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, model_validator

EvidenceStatus = Literal["confirmed", "weak", "contradicted", "not_addressed"]
PriorityLevel = Literal["must_have", "important", "nice_to_have"]
PriorityStatus = Literal["met", "partial", "not_demonstrated"]
RedFlagSeverity = Literal["low", "medium", "high"]
ChannelName = Literal[
    "web",
    "twilio_voice",
    "vapi",
    "whatsapp_text",
    "whatsapp_voice_note",
    "teams",
]
NextAction = Literal["probe", "clarify", "challenge", "move_on", "simulate", "conclude"]
Confidence = Literal["low", "medium", "high"]
GradedBy = Literal["independent_scorer", "interviewer_inline", "code_tests"]
PipelineStage = Literal[
    "invited",
    "in_progress",
    "completed",
    "under_review",
    "on_hold",
    "advanced",
    "rejected",
    "withdrawn",
    "hired",
]
IntegrityEventKind = Literal[
    "tab_hidden",
    "tab_visible",
    "window_blur",
    "window_focus",
    "paste",
    "copy",
    "code_paste",
    "fullscreen_exit",
    "multiple_displays",
    "page_reload",
    "mic_device_change",
]
IdentityStatus = Literal["verified", "failed", "pending", "incomplete", "not_performed"]
ResumeClaimSource = Literal["request_claim", "resume_text", "resume_text_generic", "demo_seed", "none"]
MAX_RUBRIC_SCORE = 4


class StartSessionRequest(BaseModel):
    resume_seed: bool = True
    template_id: str | None = None
    workflow_id: UUID | None = None
    resume_text: str | None = Field(
        default=None,
        max_length=50_000,
        description="Candidate resume text; the opening claim is extracted from it.",
    )
    resume_claim: str | None = Field(
        default=None,
        max_length=500,
        description="Explicit resume claim to open with; overrides resume_text.",
    )


class StartSessionResponse(BaseModel):
    session_id: UUID
    question_text: str
    template_id: str = "rag_architect"
    session_token: str | None = None
    workflow_id: UUID | None = None
    workflow_version: int | None = None
    workflow_deployment_id: str | None = None
    candidate_token: str | None = Field(
        default=None,
        description=(
            "Candidate-scoped token for /candidate/* endpoints (consent, integrity events, "
            "coding). It cannot drive interview turns or read reports."
        ),
    )


class TurnRequest(BaseModel):
    transcript: str


class TurnResponse(BaseModel):
    ai_text: str
    is_complete: bool


class TranscribeResponse(BaseModel):
    transcript: str


class SynthesizeRequest(BaseModel):
    text: str


class EvidenceUpdate(BaseModel):
    """One evidence-graph node update the LLM produces after hearing an answer."""

    node: str = Field(description="Evidence node id this update applies to")
    status: EvidenceStatus
    note: str = Field(description="One sentence: what the candidate said that supports this status")
    score: int | None = Field(
        default=None,
        ge=0,
        le=MAX_RUBRIC_SCORE,
        description="Anchored rubric score 0-4 for this node on this answer",
    )
    confidence: Confidence | None = Field(
        default=None, description="How sure the grader is that the score is right"
    )
    missing: str = Field(
        default="",
        description="What a strong answer would have included that this one did not",
    )
    quote: str = Field(
        default="",
        max_length=600,
        description=(
            "Exact words copied from the candidate answer that best support this score; "
            "never paraphrased"
        ),
    )


class AgentTurnDecision(BaseModel):
    """The full structured output the interview agent LLM call must produce
    each turn. The gateway never sees this — only `question_text` (as
    `ai_text`) and `is_complete` cross the HTTP boundary back to it.
    """

    evidence_updates: list[EvidenceUpdate]
    next_action: NextAction
    question_text: str
    is_complete: bool


class TranscriptSegment(BaseModel):
    turn_number: int
    speaker: Literal["ai", "candidate", "interviewer", "unknown"]
    text: str


SpeakerRole = Literal["candidate", "interviewer", "unknown"]
SpeakerConfidence = Literal["high", "medium", "none"]
ObservedStatus = Literal["awaiting_transcript", "scoring", "scored", "unavailable"]
TranscriptIssue = Literal[
    "starts_late",
    "ends_early",
    "coverage_unverified",
    "malformed_cues",
    "unattributed_speech",
    "roster_unavailable",
]
TranscriptUnavailableReason = Literal[
    "permission_denied",
    "transcripts_disabled",
    "speaker_attribution_disabled",
    "not_found",
    "empty",
    "consent_missing",
    "consent_declined",
    "meeting_cancelled",
    "processing_failed",
]


class MeetingSegment(BaseModel):
    """One timed utterance, as the meeting provider transcribed it."""

    index: int = Field(ge=0)
    start_ms: int = Field(ge=0)
    end_ms: int = Field(ge=0)
    speaker_label: str | None = Field(default=None, max_length=500)
    role: SpeakerRole
    basis: Literal[
        "attendance_email", "display_name", "ambiguous_name", "no_match", "no_speaker_label"
    ]
    confidence: SpeakerConfidence
    text: str = Field(min_length=1, max_length=50_000)


class MeetingTranscript(BaseModel):
    schema_version: Literal[1]
    provider: str = Field(min_length=1, max_length=50)
    transcript_id: str = Field(min_length=1, max_length=1_000)
    started_at_ms: int | None = None
    segments: list[MeetingSegment] = Field(min_length=1, max_length=50_000)
    issues: list[TranscriptIssue] = Field(default_factory=list)

    @model_validator(mode="after")
    def _indexes_are_unique(self) -> MeetingTranscript:
        if len({segment.index for segment in self.segments}) != len(self.segments):
            raise ValueError("segment indexes must be unique")
        return self


class TranscriptDelivery(BaseModel):
    external_id: str = Field(min_length=1, max_length=256)
    consent_recorded: Literal[True]
    transcript: MeetingTranscript


class TranscriptStatusRequest(BaseModel):
    external_id: str = Field(min_length=1, max_length=256)
    reason: TranscriptUnavailableReason


class TranscriptAccepted(BaseModel):
    session_id: UUID
    changed: bool


class SpeakerSummary(BaseModel):
    label: str | None
    role: SpeakerRole
    basis: str
    confidence: SpeakerConfidence
    segments: int


class SpeakerMappingRequest(BaseModel):
    label: str = Field(min_length=1, max_length=500)
    role: SpeakerRole


class MeetingSource(BaseModel):
    """Where in the meeting a quote was said."""

    transcript_id: str
    start_ms: int
    end_ms: int
    speaker_confidence: SpeakerConfidence
    text: str = Field(default="", exclude=True)


class ObservedInterview(BaseModel):
    status: ObservedStatus
    reason: TranscriptUnavailableReason | None = None
    updated_at: str
    providers: list[str] = Field(default_factory=list)
    transcripts: int = 0
    issues: list[TranscriptIssue] = Field(default_factory=list)
    unattributed_segments: int = 0
    sources: dict[int, list[MeetingSource]] = Field(default_factory=dict, exclude=True)


class EvidenceRecord(BaseModel):
    competency: str
    node: str
    status: EvidenceStatus
    note: str
    turn_number: int
    score: int | None = None
    confidence: Confidence | None = None
    missing: str = ""
    graded_by: GradedBy | None = None
    grader_model: str | None = None
    quote: str = ""
    quote_verified: bool | None = None


class TurnAction(BaseModel):
    """Provenance for one interviewer turn: what it decided and why."""

    turn_number: int
    requested_action: str
    applied_action: str
    parent_turn: int | None = None
    governed_reason: str | None = None
    scoring_error: str | None = None


class SessionListItem(BaseModel):
    session_id: UUID
    created_at: str
    resume_claim: str
    template_id: str = "rag_architect"
    is_complete: bool
    turn_count: int


class SessionSummary(BaseModel):
    """Recruiter-facing view — the one place all this detail is allowed to
    surface (spec §24).
    """

    session_id: UUID
    template_id: str = "rag_architect"
    resume_claim: str
    resume_claim_source: ResumeClaimSource = "demo_seed"
    is_complete: bool
    transcript: list[TranscriptSegment]
    evidence: list[EvidenceRecord]


class ReviewRequest(BaseModel):
    node: str
    reviewer: str
    decision: Literal["confirm", "reject", "needs_more_evidence"]
    note: str = ""


class ReviewCorrection(BaseModel):
    node: str
    reviewer: str
    decision: Literal["confirm", "reject", "needs_more_evidence"]
    note: str
    created_at: str


class EvidenceCitation(BaseModel):
    node: str
    status: EvidenceStatus
    transcript_turn: int
    question: str = ""
    quote: str
    note: str
    note_is_model_inference: bool = True
    score: int | None = Field(default=None, ge=0, le=MAX_RUBRIC_SCORE)
    confidence: Confidence | None = None
    missing: str = ""
    graded_by: GradedBy | None = None
    quote_verified: bool | None = Field(
        default=None,
        description=(
            "True: the quote is the exact span the grader cited, checked against the answer. "
            "False: the grader cited words the candidate did not say, so the whole answer is "
            "shown instead. None: no span was cited."
        ),
    )
    human_decision: Literal["confirm", "reject", "needs_more_evidence"] | None = None
    meeting_source: MeetingSource | None = None


class NodeAssessment(BaseModel):
    node: str
    description: str
    status: EvidenceStatus
    evidence_strength: int | None = Field(default=None, ge=0, le=3)
    max_evidence_strength: int = 3
    uncertainty: Literal["low", "medium", "high"]
    score: int | None = Field(default=None, ge=0, le=MAX_RUBRIC_SCORE)
    max_score: int = MAX_RUBRIC_SCORE
    confidence: Confidence | None = None
    missing_information: list[str] = Field(default_factory=list)
    priority: PriorityLevel = "important"
    priority_weight: int = Field(default=2, ge=1, le=5)
    priority_status: PriorityStatus = "partial"
    citations: list[EvidenceCitation] = Field(default_factory=list)
    human_review: list[ReviewCorrection] = Field(default_factory=list)


class RedFlag(BaseModel):
    code: str
    severity: RedFlagSeverity
    node: str | None = None
    message: str
    evidence_turn: int | None = None
    quote: str = ""
    source: Literal["evidence", "human_review", "session", "integrity", "assessment"] = (
        "evidence"
    )
    requires_human_review: bool = True


class QuestionScore(BaseModel):
    """Per-question view: the question, the answer, and what was scored."""

    question_turn: int
    answer_turn: int
    question: str
    answer_excerpt: str
    action: str | None = None
    follow_up_of: int | None = None
    node_scores: dict[str, int | None] = Field(default_factory=dict)
    scored: bool = True


class CodingResultSummary(BaseModel):
    task_id: str
    title: str
    node: str
    language: str
    attempts: int = 0
    passed: int = 0
    total: int = 0
    hidden_passed: int = 0
    hidden_total: int = 0
    compile_error: str | None = None
    timed_out: bool = False
    backend: str | None = None
    last_submitted_at: str | None = None


class IntegritySignal(BaseModel):
    code: str
    severity: RedFlagSeverity
    message: str
    evidence: dict[str, object] = Field(default_factory=dict)


class IntegritySummary(BaseModel):
    monitoring_consented: bool | None = None
    identity_status: IdentityStatus = "not_performed"
    identity_provider: str | None = None
    event_counts: dict[str, int] = Field(default_factory=dict)
    signals: list[IntegritySignal] = Field(default_factory=list)
    risk_level: Literal["none", "low", "medium", "high"] = "none"
    note: str = (
        "Integrity signals are prompts for human review, not findings of misconduct."
    )


class SessionReport(BaseModel):
    session_id: UUID
    template_id: str
    competency: str
    generated_from: str = "persisted transcript and evidence"
    node_assessments: list[NodeAssessment]
    evidence_coverage: float = Field(ge=0.0, le=1.0)
    priority_weighted_coverage: float = Field(default=0.0, ge=0.0, le=1.0)
    priority_gaps: list[str] = Field(default_factory=list)
    red_flags: list[RedFlag] = Field(default_factory=list)
    red_flag_count: int = 0
    contradictions: int
    overall_uncertainty: Literal["low", "medium", "high"]
    question_scores: list[QuestionScore] = Field(default_factory=list)
    grading_methods: dict[str, int] = Field(default_factory=dict)
    citation_check: dict[str, int] = Field(default_factory=dict)
    resume_claim_source: ResumeClaimSource | None = None
    coding_results: list[CodingResultSummary] = Field(default_factory=list)
    integrity: IntegritySummary | None = None
    pipeline_stage: PipelineStage | None = None
    observed: ObservedInterview | None = None
    human_review_required: bool = True
    decision_support_only: bool = True
    limitations: list[str] = Field(default_factory=list)


class ChannelSessionRequest(BaseModel):
    external_id: str = Field(min_length=1, max_length=256)
    template_id: str | None = None
    workflow_id: UUID | None = None
    mode: Literal["conducted", "observed"] = Field(
        default="conducted",
        description=(
            "conducted: the agent asks the questions. observed: people hold the interview "
            "and a meeting transcript is delivered afterwards."
        ),
    )
    candidate_name: str | None = Field(default=None, max_length=200)


class ChannelSessionResponse(BaseModel):
    channel: ChannelName
    external_id: str
    session_id: UUID
    template_id: str
    question_text: str
    new_session: bool = False
    workflow_id: UUID | None = None
    workflow_version: int | None = None
    workflow_deployment_id: str | None = None


class ChannelMessageRequest(BaseModel):
    external_id: str = Field(min_length=1, max_length=256)
    event_id: str = Field(min_length=1, max_length=256)
    text: str = Field(min_length=1, max_length=20_000)
    template_id: str | None = None


class ChannelMessageResponse(BaseModel):
    channel: ChannelName
    external_id: str
    session_id: UUID
    ai_text: str
    is_complete: bool
    duplicate: bool = False


class PrioritySetting(BaseModel):
    node: str
    priority: PriorityLevel
    weight: int | None = Field(default=None, ge=1, le=5)


class PriorityUpdateRequest(BaseModel):
    priorities: list[PrioritySetting]


class PrioritiesResponse(BaseModel):
    session_id: UUID
    priorities: list[PrioritySetting]


class ComplianceCategoryView(BaseModel):
    id: str
    label: str
    description: str
    enabled: bool
    patterns: list[str]
    updated_at: str | None = None


class CompliancePolicyResponse(BaseModel):
    categories: list[ComplianceCategoryView]


class ComplianceCategoryUpdate(BaseModel):
    label: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    enabled: bool | None = None
    patterns: list[str] | None = Field(default=None, max_length=50)


class ResumePolicyRequest(BaseModel):
    enabled: bool
    window_minutes: int = Field(default=1440, ge=5, le=10080)


class ResumePolicyResponse(BaseModel):
    session_id: UUID
    enabled: bool
    window_minutes: int
    deadline: str | None
    resume_count: int


class ResumeResponse(BaseModel):
    session_id: UUID
    question_text: str
    turn_count: int
    resume_deadline: str | None
    resume_count: int
    is_complete: bool

class InterviewMetadata(BaseModel):
    session_id: UUID
    position_title: str | None = None
    candidate_name: str | None = None
    candidate_email: str | None = None
    interviewer_name: str | None = None
    interviewer_email: str | None = None
    scheduled_at: str | None = None
    duration_minutes: int = 60
    status: str = "scheduled"
    location: str | None = None
    meeting_url: str | None = None
    notes: str | None = None
    created_at: str
    updated_at: str


class InterviewMetadataRequest(BaseModel):
    position_title: str | None = None
    candidate_name: str | None = None
    candidate_email: str | None = None
    interviewer_name: str | None = None
    interviewer_email: str | None = None
    scheduled_at: str | None = None
    duration_minutes: int = 60
    status: str = "scheduled"
    location: str | None = None
    meeting_url: str | None = None
    notes: str | None = None


class InterviewMetadataResponse(BaseModel):
    session_id: UUID
    position_title: str | None = None
    candidate_name: str | None = None
    candidate_email: str | None = None
    interviewer_name: str | None = None
    interviewer_email: str | None = None
    scheduled_at: str | None = None
    duration_minutes: int = 60
    status: str
    location: str | None = None
    meeting_url: str | None = None
    notes: str | None = None
    created_at: str
    updated_at: str


class CodeSubmissionRequest(BaseModel):
    code: str = Field(min_length=1, max_length=20_000)


class ConsentRequest(BaseModel):
    monitoring: bool


class SelfIdRequest(BaseModel):
    """Voluntary self-identification, used only for aggregate fairness checks."""

    responses: dict[str, str] = Field(
        default_factory=dict,
        max_length=8,
        description=(
            "Any of gender, ethnicity, age_band, disability, veteran_status; "
            "'prefer_not_to_say' is always accepted"
        ),
    )


class IntegrityEvent(BaseModel):
    kind: IntegrityEventKind
    at: int | None = Field(default=None, description="Client epoch milliseconds")
    chars: int | None = Field(default=None, ge=0, le=10_000_000)
    duration_ms: int | None = Field(default=None, ge=0, le=86_400_000)
    count: int | None = Field(default=None, ge=0, le=64)


class IntegrityEventBatch(BaseModel):
    events: list[IntegrityEvent] = Field(min_length=1, max_length=50)


class IdentityCheckRequest(BaseModel):
    provider: str = Field(min_length=1, max_length=80)
    status: IdentityStatus
    reference: str = Field(default="", max_length=200)
    detail: str = Field(default="", max_length=1_000)


class StageUpdateRequest(BaseModel):
    stage: PipelineStage
    note: str = Field(default="", max_length=1_000)


class AtsLinkRequest(BaseModel):
    system: str = Field(min_length=1, max_length=60)
    candidate_id: str = Field(default="", max_length=200)
    application_id: str = Field(default="", max_length=200)


class WebhookCreateRequest(BaseModel):
    url: str = Field(min_length=8, max_length=2_000)
    events: list[str] = Field(min_length=1, max_length=20)


class ResumeScreenRequest(BaseModel):
    job_description: str = Field(min_length=20, max_length=50_000)
    resume_text: str = Field(min_length=20, max_length=50_000)


class JdTemplateRequest(BaseModel):
    job_description: str = Field(min_length=20, max_length=50_000)
    title: str | None = Field(default=None, max_length=160)
    role: str | None = Field(default=None, max_length=160)
    create_workflow: bool = False
    workflow_name: str | None = Field(default=None, max_length=120)
