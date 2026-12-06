"""Independent scorer, turn-policy governor, resume claims, ASR language, eval harness."""

from __future__ import annotations

import csv
import io
import json

import aiosqlite
import pytest
from fastapi.testclient import TestClient
from pyinterviewbot_ai import agent, db, evaluation, scoring, turn_policy
from pyinterviewbot_ai.asr_config import AsrLanguageError, whisper_language
from pyinterviewbot_ai.models import AgentTurnDecision, EvidenceUpdate, TurnAction
from pyinterviewbot_ai.providers import ProviderCapabilities
from pyinterviewbot_ai.resume import claim_for_session

LONG = "I owned the retry layer with idempotency keys, backoff with jitter and a dead-letter queue."


class ScriptedModel:
    """Interviewer and grader with independently scripted outputs."""

    def __init__(self, *, interview, score=None, score_error=None) -> None:
        """Script the interviewer and grader callbacks separately."""
        self.interview = interview
        self.score = score
        self.score_error = score_error
        self.prompts: list[tuple[str, str]] = []

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(name="scripted", kind="llm", local=True)

    async def health(self) -> bool:
        return True

    async def decide(self, system_prompt, user_prompt, context) -> AgentTurnDecision:
        self.prompts.append((context.purpose, system_prompt))
        if context.purpose == "score":
            if self.score_error:
                raise RuntimeError(self.score_error)
            return self.score(context)
        return self.interview(context)


def _install(monkeypatch, model: ScriptedModel) -> None:
    monkeypatch.setattr(agent, "get_language_model", lambda: model)
    monkeypatch.setattr(scoring, "get_language_model", lambda: model)


def _start(client: TestClient, headers, **body) -> str:
    body.setdefault("template_id", "backend_engineer")
    response = client.post("/sessions", json=body, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()["session_id"]


def _turn(client: TestClient, headers, session_id: str, text: str) -> dict:
    response = client.post(
        f"/sessions/{session_id}/turn", json={"transcript": text}, headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()


def _question(text: str, action: str = "move_on", evidence=None) -> AgentTurnDecision:
    return AgentTurnDecision(
        evidence_updates=evidence or [],
        next_action=action,
        question_text=text,
        is_complete=False,
    )


# --- independent scoring -------------------------------------------------


def test_separate_mode_records_grader_scores_not_interviewer_evidence(
    client, auth_headers, monkeypatch
) -> None:
    def interview(context):
        if context.turn_number == 0:
            return _question("Tell me about a system you built.", "probe")
        # The interviewer tries to grade; separate mode must ignore it.
        bogus = [EvidenceUpdate(node="consistency", status="confirmed", note="interviewer")]
        return _question("How did you handle ordering?", "move_on", bogus)

    def score(context):
        assert context.latest_question == "Tell me about a system you built."
        return _question(
            "",
            evidence=[
                EvidenceUpdate(
                    node="failure_handling",
                    status="confirmed",
                    note="Described idempotency keys and a DLQ.",
                    score=4,
                    confidence="high",
                    missing="",
                )
            ],
        )

    model = ScriptedModel(interview=interview, score=score)
    _install(monkeypatch, model)
    session_id = _start(client, auth_headers)
    _turn(client, auth_headers, session_id, LONG)

    summary = client.get(f"/sessions/{session_id}/summary", headers=auth_headers).json()
    assert [(e["node"], e["score"], e["graded_by"]) for e in summary["evidence"]] == [
        ("failure_handling", 4, "independent_scorer")
    ]
    assert summary["evidence"][0]["grader_model"] == "scripted"
    # The grader got its own rubric prompt, not the interviewer persona.
    score_prompts = [p for purpose, p in model.prompts if purpose == "score"]
    assert score_prompts and "independent interview evaluator" in score_prompts[0]


def test_inline_mode_keeps_single_call_and_labels_it(client, auth_headers, monkeypatch) -> None:
    monkeypatch.setenv("PYINTERVIEWBOT_SCORING_MODE", "inline")

    def interview(context):
        if context.turn_number == 0:
            return _question("Opening?", "probe")
        return _question(
            "Next?",
            "move_on",
            [EvidenceUpdate(node="consistency", status="weak", note="vague")],
        )

    model = ScriptedModel(interview=interview, score_error="must not be called")
    _install(monkeypatch, model)
    session_id = _start(client, auth_headers)
    _turn(client, auth_headers, session_id, "it was ok")
    evidence = client.get(f"/sessions/{session_id}/summary", headers=auth_headers).json()[
        "evidence"
    ]
    assert evidence[0]["graded_by"] == "interviewer_inline"
    assert evidence[0]["score"] == 1  # derived from status when the model omits it
    assert evidence[0]["confidence"] == "low"
    assert all(purpose == "interview" for purpose, _ in model.prompts)


def test_unknown_scoring_mode_fails_closed(monkeypatch) -> None:
    monkeypatch.setenv("PYINTERVIEWBOT_SCORING_MODE", "vibes")
    with pytest.raises(scoring.ScoringConfigError):
        scoring.scoring_mode()


def test_grader_failure_keeps_interview_going_and_is_reported(
    client, auth_headers, monkeypatch
) -> None:
    def interview(context):
        return _question(f"Question {context.turn_number}?", "move_on")

    _install(monkeypatch, ScriptedModel(interview=interview, score_error="grader down"))
    session_id = _start(client, auth_headers)
    reply = _turn(client, auth_headers, session_id, LONG)
    assert reply["ai_text"] == "Question 1?"

    report = client.get(f"/sessions/{session_id}/report", headers=auth_headers).json()
    codes = [flag["code"] for flag in report["red_flags"]]
    assert "answer_not_scored" in codes
    assert report["question_scores"][0]["scored"] is False


def test_normalize_updates_enforces_rubric_consistency() -> None:
    updates = [
        EvidenceUpdate(node="a", status="weak", note="vague", score=4, confidence="high"),
        EvidenceUpdate(node="a", status="confirmed", note="dup", score=4),
        EvidenceUpdate(node="b", status="confirmed", note="", score=3, confidence="high"),
        EvidenceUpdate(node="c", status="not_addressed", note="x"),
        EvidenceUpdate(node="zzz", status="confirmed", note="unknown node", score=4),
    ]
    scored = scoring.normalize_updates(
        updates, {"a", "b", "c"}, graded_by="independent_scorer", grader_model="m"
    )
    assert [(s.update.node, s.update.score, s.update.confidence) for s in scored] == [
        ("a", 2, "low"),  # score clamped into the "weak" band; confidence dropped
        ("b", 3, "low"),  # no justification note -> low confidence
    ]


def test_scorer_prompt_excludes_style_and_protected_traits() -> None:
    from pyinterviewbot_ai.templates import get_template

    prompt = scoring.scorer_system_prompt(get_template("backend_engineer"))
    assert "accent" in prompt and "protected characteristic" in prompt
    assert "failure_handling" in prompt and "0-4" in prompt


# --- turn-policy governor -------------------------------------------------


def _actions(*applied: str) -> list[TurnAction]:
    result = []
    for index, action in enumerate(applied):
        parent = 0 if action in turn_policy.FOLLOW_UP_ACTIONS else None
        result.append(
            TurnAction(
                turn_number=index,
                requested_action=action,
                applied_action=action,
                parent_turn=parent,
            )
        )
    return result


def _govern(**overrides):
    params = {
        "requested": "probe",
        "model_complete": False,
        "question": "Can you go deeper?",
        "turn_number": 3,
        "prior_actions": _actions("open", "probe", "probe"),
        "asked_questions": ["Bank one?"],
        "question_bank": ("Bank one?", "Bank two?"),
        "force_conclude": False,
        "closing_remark": "Thanks.",
    }
    params.update(overrides)
    return turn_policy.govern(**params)


def test_follow_up_cap_moves_to_next_unasked_bank_question() -> None:
    governed = _govern()
    assert (governed.action, governed.question, governed.reason) == (
        "move_on",
        "Bank two?",
        "follow_up_cap",
    )


def test_follow_up_cap_with_exhausted_bank_concludes() -> None:
    governed = _govern(asked_questions=["Bank one?", "Bank two?"])
    assert governed.is_complete and governed.question == "Thanks."
    assert governed.reason == "follow_up_cap_bank_exhausted"


def test_follow_up_under_cap_links_to_parent_question() -> None:
    governed = _govern(prior_actions=_actions("open", "probe"))
    assert governed.action == "probe" and governed.parent_turn == 0
    first = _govern(prior_actions=_actions("open"), turn_number=1)
    assert first.parent_turn == 0


def test_cap_is_configurable(monkeypatch) -> None:
    monkeypatch.setenv("PYINTERVIEWBOT_MAX_FOLLOW_UPS", "5")
    assert _govern().action == "probe"


def test_conclude_and_force_conclude() -> None:
    assert _govern(requested="conclude").is_complete
    assert _govern(model_complete=True).reason == "completion_signal"
    forced = _govern(requested="move_on", force_conclude=True)
    assert forced.is_complete and forced.reason == "max_turns_reached"


def test_repeated_question_is_replaced() -> None:
    governed = _govern(
        requested="move_on", question="bank ONE?", prior_actions=_actions("open")
    )
    assert (governed.question, governed.reason) == ("Bank two?", "duplicate_question")


def test_follow_up_cap_end_to_end_with_provenance(client, auth_headers, monkeypatch) -> None:
    def interview(context):
        if context.turn_number == 0:
            return _question("Walk me through a distributed system you designed.", "probe")
        return _question(f"Can you be more specific, part {context.turn_number}?", "probe")

    def score(context):
        return _question("")

    _install(monkeypatch, ScriptedModel(interview=interview, score=score))
    session_id = _start(client, auth_headers)
    replies = [_turn(client, auth_headers, session_id, "hmm")["ai_text"] for _ in range(3)]
    assert replies[0].startswith("Can you be more specific")
    assert replies[1].startswith("Can you be more specific")
    # Third consecutive probe exceeds the cap of 2 -> next unasked bank question.
    assert replies[2] == (
        "Walk me through a distributed system you designed, and the part you personally owned."
    )

    actions = client.get(f"/sessions/{session_id}/report", headers=auth_headers).json()[
        "question_scores"
    ]
    assert [(q["answer_turn"], q["action"], q["follow_up_of"]) for q in actions] == [
        (1, "open", None),
        (2, "probe", 0),
        (3, "probe", 0),
    ]


def test_mock_interview_reports_per_question_scores(client, auth_headers) -> None:
    session_id = _start(client, auth_headers)
    for _ in range(3):
        _turn(client, auth_headers, session_id, LONG)
    report = client.get(f"/sessions/{session_id}/report", headers=auth_headers).json()
    assert report["grading_methods"] == {"independent_scorer": 3}
    assert all(item["score"] == 4 for item in report["node_assessments"])
    assert all(item["citations"][0]["question"] for item in report["node_assessments"])
    assert [q["node_scores"] for q in report["question_scores"]] == [
        {"failure_handling": 4},
        {"consistency": 4},
        {"incident_response": 4},
    ]

    exported = client.get(
        f"/sessions/{session_id}/report/export?format=csv", headers=auth_headers
    )
    rows = list(csv.DictReader(io.StringIO(exported.text)))
    assert {row["score"] for row in rows} == {"4"}
    assert rows[0]["graded_by"] == "independent_scorer"
    markdown = client.get(
        f"/sessions/{session_id}/report/export?format=markdown", headers=auth_headers
    ).text
    assert "## Per-question scores" in markdown


# --- resume claims --------------------------------------------------------

RESUME = """Jane Candidate
Senior engineer, 8 years.
- Migrated reporting to a Snowflake warehouse used by finance.
- Built a Kafka consumer platform with idempotent writes and replay tooling.
"""


def test_claim_selection_order() -> None:
    claim, source = claim_for_session("distributed_systems", resume_text=RESUME)
    assert source == "resume_text" and "Kafka" in claim.text
    claim, source = claim_for_session("rag_architecture", resume_text=RESUME)
    assert source == "resume_text_generic" and claim.text
    claim, source = claim_for_session(
        "rag_architecture", resume_claim='Shipped "RAG"\n search', resume_text=RESUME
    )
    assert (claim.text, source) == ("Shipped 'RAG' search", "request_claim")
    assert claim_for_session("rag_architecture")[1] == "demo_seed"
    assert claim_for_session("rag_architecture", allow_demo_seed=False)[0].text == ""


def test_session_uses_candidate_resume_and_reports_source(client, auth_headers) -> None:
    session_id = _start(client, auth_headers, resume_text=RESUME)
    summary = client.get(f"/sessions/{session_id}/summary", headers=auth_headers).json()
    assert summary["resume_claim_source"] == "resume_text"
    assert "Kafka consumer platform" in summary["resume_claim"]
    report = client.get(f"/sessions/{session_id}/report", headers=auth_headers).json()
    assert "demo_resume_claim" not in [f["code"] for f in report["red_flags"]]


def test_demo_seed_is_flagged_and_can_be_disabled(client, auth_headers) -> None:
    seeded = _start(client, auth_headers)
    report = client.get(f"/sessions/{seeded}/report", headers=auth_headers).json()
    assert "demo_resume_claim" in [f["code"] for f in report["red_flags"]]

    unseeded = _start(client, auth_headers, resume_seed=False)
    summary = client.get(f"/sessions/{unseeded}/summary", headers=auth_headers).json()
    assert summary["resume_claim"] == "" and summary["resume_claim_source"] == "none"


def test_opening_prompt_without_claim_does_not_invent_one() -> None:
    from pyinterviewbot_ai.templates import get_template

    prompt = agent._opening_prompt("", get_template("backend_engineer"))
    assert "No resume claim is available" in prompt


# --- ASR language ---------------------------------------------------------


def test_whisper_language_rules(monkeypatch) -> None:
    assert whisper_language("hi", "small") == "hi"
    assert whisper_language("auto", "small") is None
    assert whisper_language("auto", "small.en") == "en"
    with pytest.raises(AsrLanguageError):
        whisper_language("hi", "small.en")
    monkeypatch.setenv("PYINTERVIEWBOT_ASR_LANGUAGE", "ta")
    assert whisper_language(None, "medium") == "ta"


def test_default_model_follows_language(monkeypatch) -> None:
    from pyinterviewbot_ai.asr_config import default_whisper_model

    monkeypatch.delenv("WHISPER_MODEL", raising=False)
    assert default_whisper_model() == "small.en"
    monkeypatch.setenv("PYINTERVIEWBOT_ASR_LANGUAGE", "hi")
    assert default_whisper_model() == "small"
    monkeypatch.setenv("WHISPER_MODEL", "large-v3")
    assert default_whisper_model() == "large-v3"


def test_transcribe_endpoint_accepts_language(client, auth_headers) -> None:
    ok = client.post(
        "/asr/transcribe?language=hi", content=b"\x00\x00" * 100, headers=auth_headers
    )
    assert ok.status_code == 200
    bad = client.post(
        "/asr/transcribe?language=../x", content=b"\x00\x00", headers=auth_headers
    )
    assert bad.status_code == 422


# --- persistence + evaluation harness ------------------------------------


async def test_legacy_evidence_table_is_migrated(tmp_path, monkeypatch) -> None:
    path = tmp_path / "legacy.db"
    monkeypatch.setattr(db, "DB_PATH", str(path))
    async with aiosqlite.connect(path) as conn:
        await conn.execute(
            "CREATE TABLE evidence (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, "
            "competency TEXT, node TEXT, status TEXT, note TEXT, turn_number INTEGER, "
            "created_at TEXT)"
        )
        await conn.commit()
    await db.init_db()
    await db.init_db()  # idempotent
    async with aiosqlite.connect(path) as conn:
        cursor = await conn.execute("PRAGMA table_info(evidence)")
        columns = {row[1] for row in await cursor.fetchall()}
    assert {"score", "confidence", "missing", "graded_by", "grader_model"} <= columns


async def test_evaluation_harness_metrics_on_mock() -> None:
    items = evaluation.load_dataset()
    assert len(items) >= 10
    assert {item.label_source for item in items} == {"synthetic_reference"}
    report = await evaluation.evaluate(items, runs=2)
    assert report.items == len(items) and report.labelled_pairs >= len(items)
    assert 0.0 <= report.status_agreement <= 1.0
    assert report.evidence_attached == 1.0
    assert report.repeatability == 1.0  # the mock grader is deterministic
    assert report.errors == 0
    assert set(report.targets_met) == {"status_agreement", "evidence_attached"}


def test_evaluation_rejects_labels_for_unknown_nodes(tmp_path) -> None:
    bad = tmp_path / "bad.jsonl"
    bad.write_text(
        json.dumps(
            {
                "id": "x",
                "template_id": "backend_engineer",
                "question": "q",
                "answer": "a",
                "labels": {"not_a_node": {"status": "weak", "score": 1}},
            }
        )
    )
    with pytest.raises(ValueError, match="unknown nodes"):
        evaluation.load_dataset(bad)


def test_evaluation_cli_enforce_exit_code(capsys, monkeypatch) -> None:
    # The CLI sets the provider env var; register it so teardown restores it.
    monkeypatch.setenv("PYINTERVIEWBOT_LLM_PROVIDER", "mock")
    assert evaluation.main(["--provider", "mock"]) == 0
    assert evaluation.main(["--provider", "mock", "--enforce"]) == 1
    assert "non-human labels" in capsys.readouterr().err
