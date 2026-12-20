"""Meeting transcripts through consent, attribution, grading and the report."""

import asyncio
import json
import time

import pytest
from pyinterviewbot_ai import db, observed, scoring

OTHER = {"X-API-Key": "other-key"}
ANSWER = (
    "We used hybrid retrieval with BM25 and embeddings, then a cross-encoder reranker, "
    "and recall improved from 70 to 90 percent on our labelled set."
)


def segment(index, role, text, *, label=None, confidence="high", basis="attendance_email"):
    return {
        "index": index,
        "start_ms": index * 10_000,
        "end_ms": index * 10_000 + 8_000,
        "speaker_label": label or {"candidate": "Priya Shah", "interviewer": "Dana"}.get(role),
        "role": role,
        "basis": basis,
        "confidence": confidence,
        "text": text,
    }


def transcript(*segments, transcript_id="t1", issues=(), started=1_000):
    return {
        "schema_version": 1,
        "provider": "teams",
        "transcript_id": transcript_id,
        "started_at_ms": started,
        "segments": list(segments),
        "issues": list(issues),
    }


BASIC = transcript(
    segment(0, "interviewer", "How did you design retrieval?"),
    segment(1, "candidate", "Good question."),
    segment(2, "candidate", ANSWER),
    segment(3, "interviewer", "Thanks."),
)


@pytest.fixture
def api(client, auth_headers, monkeypatch):
    monkeypatch.setattr(observed, "RETRY_DELAYS_S", (0.0,))
    monkeypatch.setenv(
        "PYINTERVIEWBOT_PRINCIPALS",
        json.dumps(
            {
                key: {"subject": subject, "roles": ["owner"]}
                for key, subject in (("test-key", "test-tenant"), ("other-key", "other"))
            }
        ),
    )

    class Api:
        session = None

        def start(self, **extra):
            response = client.post(
                "/channels/teams/sessions",
                json={
                    "external_id": "req-1",
                    "mode": "observed",
                    "candidate_name": "Priya Shah",
                    **extra,
                },
                headers=auth_headers,
            )
            assert response.status_code == 200, response.text
            self.session = response.json()["session_id"]
            return response.json()

        def deliver(self, body=BASIC, headers=auth_headers, consent=True):
            return client.post(
                "/channels/teams/transcripts",
                json={"external_id": "req-1", "consent_recorded": consent, "transcript": body},
                headers=headers,
            )

        def status(self, reason, headers=auth_headers):
            return client.post(
                "/channels/teams/transcripts/status",
                json={"external_id": "req-1", "reason": reason},
                headers=headers,
            )

        def get(self, path, headers=auth_headers):
            return client.get(f"/sessions/{self.session}/{path}", headers=headers)

        def map(self, label, role, headers=auth_headers):
            return client.put(
                f"/sessions/{self.session}/speakers",
                json={"label": label, "role": role},
                headers=headers,
            )

        def report(self):
            """Wait for background grading, then return the report."""
            for _ in range(200):
                report = self.get("report").json()
                if report["observed"]["status"] != "scoring":
                    return report
                time.sleep(0.02)
            raise AssertionError("grading did not finish")

        def flags(self):
            return {flag["code"] for flag in self.report()["red_flags"]}

    return Api()


def citations(report):
    return [c for node in report["node_assessments"] for c in node["citations"]]


def test_transcript_becomes_timed_evidence(api):
    assert api.start()["question_text"] == ""
    assert "transcript_pending" in api.flags()
    assert api.deliver().status_code == 202
    report = api.report()
    found = citations(report)
    assert found
    for citation in found:
        assert citation["transcript_turn"] == 1
        assert citation["question"] == "How did you design retrieval?"
        assert citation["quote"] in f"Good question. {ANSWER}"
        source = citation["meeting_source"]
        assert source["transcript_id"] == "t1"
        assert source["start_ms"] in (10_000, 20_000)
        assert source["end_ms"] == 28_000
    for _ in range(100):
        if api.get("report").json()["pipeline_stage"] == "completed":
            break
        time.sleep(0.02)
    else:
        raise AssertionError("the session never completed")
    assert report["question_scores"][0]["scored"] is True
    summary = api.get("summary").json()
    assert [s["speaker"] for s in summary["transcript"]] == [
        "interviewer",
        "candidate",
        "interviewer",
    ]


def test_grader_never_receives_the_name_or_other_speakers(api, monkeypatch):
    seen = []
    original = scoring.score_answer

    async def spy(template, graph, **kwargs):
        seen.append(kwargs)
        return await original(template, graph, **kwargs)

    monkeypatch.setattr(scoring, "score_answer", spy)
    api.start()
    api.deliver(
        transcript(
            segment(0, "unknown", "I built everything.", label="Sam", confidence="none"),
            segment(1, "candidate", ANSWER),
        )
    )
    api.report()
    assert [call["answer"] for call in seen] == [ANSWER]
    assert seen[0]["candidate_names"] == ("Priya Shah",)
    assert seen[0]["question"] == ""


def test_unknown_speakers_are_graded_only_after_a_recruiter_names_them(api):
    api.start()
    unknown = {"confidence": "none", "basis": "no_match", "label": "Guest 1"}
    api.deliver(
        transcript(
            segment(0, "interviewer", "How did you design retrieval?"),
            segment(1, "unknown", ANSWER, **unknown),
        )
    )
    report = api.report()
    assert citations(report) == []
    codes = {flag["code"] for flag in report["red_flags"]}
    assert {"speakers_unidentified", "no_candidate_speech"} <= codes

    assert api.map("Nobody", "candidate").status_code == 404
    assert api.map("guest 1", "candidate", OTHER).status_code == 404
    speakers = api.map("guest 1", "candidate").json()
    assert {"recruiter"} == {s["basis"] for s in speakers if s["label"] == "Guest 1"}
    report = api.report()
    assert citations(report)
    assert "speakers_unidentified" not in {flag["code"] for flag in report["red_flags"]}


def test_redelivery_is_idempotent_and_a_correction_replaces(api, client, auth_headers):
    api.start()
    assert api.deliver().json()["changed"] is True
    first = citations(api.report())
    assert api.deliver().json()["changed"] is False
    assert citations(api.report()) == first

    node = first[0]["node"]
    client.post(
        f"/sessions/{api.session}/review",
        json={"node": node, "reviewer": "r", "decision": "confirm"},
        headers=auth_headers,
    )
    assert "evidence_changed_after_review" not in api.flags()
    corrected = transcript(
        segment(0, "interviewer", "How did you design retrieval?"),
        segment(1, "interviewer", ANSWER),
    )
    assert api.deliver(corrected).json()["changed"] is True
    report = api.report()
    assert citations(report) == []
    codes = {flag["code"] for flag in report["red_flags"]}
    assert {"evidence_changed_after_review", "no_candidate_speech"} <= codes


def test_later_transcript_is_ordered_by_meeting_time(api):
    api.start()
    api.deliver(transcript(segment(0, "candidate", "Second part."), transcript_id="b", started=9))
    api.deliver(transcript(segment(0, "interviewer", "First part?"), transcript_id="c", started=5))
    api.report()
    texts = [s["text"] for s in api.get("summary").json()["transcript"]]
    assert texts == ["First part?", "Second part."]


def test_consent_is_required_and_withdrawal_removes_everything(api):
    api.start()
    assert api.deliver(consent=False).status_code == 422
    api.deliver()
    assert citations(api.report())
    assert api.status("consent_declined").status_code == 202
    report = api.report()
    assert citations(report) == []
    assert report["observed"]["reason"] == "consent_declined"
    assert api.get("summary").json()["transcript"] == []
    assert api.get("speakers").json() == []


@pytest.mark.parametrize("reason", ["not_found", "permission_denied", "speaker_attribution_disabled"])
def test_unavailable_transcripts_are_stated(api, reason):
    api.start()
    api.status(reason)
    report = api.report()
    assert report["observed"]["reason"] == reason
    assert report["evidence_coverage"] == 0
    assert "transcript_unavailable" in {flag["code"] for flag in report["red_flags"]}


def test_incomplete_and_name_only_transcripts_are_flagged(api):
    api.start()
    body = transcript(
        segment(0, "candidate", ANSWER, confidence="medium", basis="display_name"),
        issues=["starts_late", "coverage_unverified"],
    )
    api.deliver(body)
    assert {
        "transcript_starts_late",
        "transcript_coverage_unverified",
        "candidate_matched_by_name",
    } <= api.flags()


def test_grader_failure_is_reported_not_hidden(api, monkeypatch):
    async def broken(*_args, **_kwargs):
        return scoring.ScoringOutcome(error="TimeoutError: grader")

    monkeypatch.setattr(scoring, "score_answer", broken)
    api.start()
    api.deliver()
    report = api.report()
    assert "answer_not_scored" in {flag["code"] for flag in report["red_flags"]}
    assert report["question_scores"][0]["scored"] is False


def test_modes_do_not_mix(api, client, auth_headers):
    api.start()
    message = {"external_id": "req-1", "event_id": "e", "text": "hello"}
    response = client.post("/channels/teams/messages", json=message, headers=auth_headers)
    assert response.status_code == 409
    turn = client.post(
        f"/sessions/{api.session}/turn", json={"transcript": "hi"}, headers=auth_headers
    )
    assert turn.status_code == 409
    again = client.post(
        "/channels/teams/sessions", json={"external_id": "req-1"}, headers=auth_headers
    )
    assert again.status_code == 409
    client.post("/channels/teams/sessions", json={"external_id": "c"}, headers=auth_headers)
    delivery = {"external_id": "c", "consent_recorded": True, "transcript": BASIC}
    response = client.post("/channels/teams/transcripts", json=delivery, headers=auth_headers)
    assert response.status_code == 409


def test_other_tenants_cannot_reach_the_meeting(api):
    api.start()
    assert api.deliver(headers=OTHER).status_code == 404
    assert api.status("consent_declined", headers=OTHER).status_code == 404
    assert api.get("speakers", headers=OTHER).status_code == 404


def test_delete_removes_every_meeting_row(api, client, auth_headers):
    api.start()
    api.deliver()
    api.map("Dana", "unknown")
    api.report()
    assert client.delete(f"/sessions/{api.session}", headers=auth_headers).status_code == 200

    async def rows():
        counts = {}
        async with db.connect() as conn:
            for table in (
                "observed_interviews",
                "meeting_transcripts",
                "meeting_segments",
                "speaker_mappings",
                "interview_metadata",
                "transcript_segments",
                "evidence",
            ):
                cursor = await conn.execute(f"SELECT COUNT(*) FROM {table}")
                counts[table] = (await cursor.fetchone())[0]
        return counts

    assert set(asyncio.run(rows()).values()) == {0}


def test_grading_resumes_after_a_crash_without_repeating(api, monkeypatch):
    calls = []
    original = scoring.score_answer

    async def crash_on_second(template, graph, **kwargs):
        calls.append(kwargs["turn_number"])
        if calls == [1, 2]:
            raise RuntimeError("process died")
        return await original(template, graph, **kwargs)

    monkeypatch.setattr(scoring, "score_answer", crash_on_second)
    api.start()
    api.deliver(
        transcript(
            segment(0, "candidate", ANSWER),
            segment(1, "interviewer", "And evaluation?"),
            segment(2, "candidate", ANSWER),
        )
    )
    for _ in range(200):
        if calls == [1, 2]:
            break
        time.sleep(0.02)

    async def restart():
        async with db.connect() as conn:
            await conn.execute("UPDATE observed_interviews SET lease_until = NULL")
            await conn.commit()
        await observed.score_pending()

    asyncio.run(restart())
    assert calls == [1, 2, 2]
    assert api.report()["observed"]["status"] == "scored"
