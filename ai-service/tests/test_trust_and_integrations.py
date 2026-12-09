"""Grounded citations, fairness monitoring, device reuse, ID checks, ATS notes."""

from __future__ import annotations

import hashlib
import hmac
import json
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from pyinterviewbot_ai import ats_connectors, identity_providers, webhooks
from pyinterviewbot_ai.evaluation import counterfactual_variants
from pyinterviewbot_ai.fairness import FairnessError, clean_responses, summarize
from pyinterviewbot_ai.models import EvidenceRecord, EvidenceUpdate, TranscriptSegment
from pyinterviewbot_ai.report import build_report
from pyinterviewbot_ai.scoring import normalize_updates, verify_quote
from pyinterviewbot_ai.templates import get_template

ANSWER = (
    "We partitioned the topic by account id so ordering held per account, and used an "
    "outbox table so the database write and the event publish could never diverge."
)


@pytest.fixture(autouse=True)
def manual_dispatch(monkeypatch):
    monkeypatch.setenv("PYINTERVIEWBOT_WEBHOOK_DISPATCH", "manual")
    yield
    webhooks.transport = None
    ats_connectors.transport = None
    ats_connectors._token_cache.clear()
    identity_providers.transport = None


def _start(client: TestClient, headers, template_id="backend_engineer") -> dict:
    response = client.post("/sessions", json={"template_id": template_id}, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _cand(body: dict) -> dict[str, str]:
    return {"X-Candidate-Token": body["candidate_token"]}


def _complete(client: TestClient, headers, sid: str) -> None:
    for _ in range(8):
        turn = client.post(f"/sessions/{sid}/turn", json={"transcript": ANSWER}, headers=headers)
        assert turn.status_code == 200, turn.text
        if turn.json()["is_complete"]:
            return
    raise AssertionError("interview did not complete")


# --- grounded citations -------------------------------------------------------


def test_verify_quote_accepts_exact_spans_only() -> None:
    assert verify_quote("Partitioned the topic, by account ID", ANSWER)
    assert verify_quote("we used kafka transactions", ANSWER) is None
    assert verify_quote("account id so ordering", ANSWER)
    assert verify_quote("ordering account", ANSWER) is None  # not contiguous
    assert verify_quote("   ", ANSWER) is None


def test_invented_quote_is_dropped_and_confidence_lowered() -> None:
    updates = [
        EvidenceUpdate(
            node="failure_handling",
            status="confirmed",
            note="Used an outbox.",
            score=4,
            confidence="high",
            quote="used an outbox table so the database write",
        ),
        EvidenceUpdate(
            node="ownership",
            status="confirmed",
            note="Owned it.",
            score=4,
            confidence="high",
            quote="I personally led the migration",
        ),
    ]
    scored = normalize_updates(
        updates,
        {"failure_handling", "ownership"},
        graded_by="independent_scorer",
        grader_model="m",
        answer=ANSWER,
    )
    good, bad = scored
    assert good.quote_verified is True and good.update.confidence == "high"
    assert bad.quote_verified is False
    assert bad.update.quote == "" and bad.update.confidence == "low"


def test_report_uses_verified_span_and_flags_unverified_quotes() -> None:
    template = get_template("backend_engineer")
    node = template.nodes[0].id
    other = template.nodes[1].id
    transcript = [
        TranscriptSegment(turn_number=0, speaker="ai", text="Tell me about retries."),
        TranscriptSegment(turn_number=1, speaker="candidate", text=ANSWER),
    ]
    evidence = [
        EvidenceRecord(
            competency=template.competency, node=node, status="confirmed", note="n",
            turn_number=1, score=4, confidence="high", graded_by="independent_scorer",
            quote="used an outbox table", quote_verified=True,
        ),
        EvidenceRecord(
            competency=template.competency, node=other, status="confirmed", note="n",
            turn_number=1, score=3, confidence="low", graded_by="independent_scorer",
            quote="", quote_verified=False,
        ),
    ]
    report = build_report(uuid4(), template, transcript, evidence, is_complete=True)
    by_node = {a.node: a for a in report.node_assessments}
    assert by_node[node].citations[0].quote == "used an outbox table"
    assert by_node[node].citations[0].quote_verified is True
    assert by_node[other].citations[0].quote == ANSWER
    assert report.citation_check == {
        "verified_spans": 1,
        "quotes_not_in_answer": 1,
        "whole_answer_only": 0,
    }
    assert any(f.code == "grader_quote_not_in_answer" for f in report.red_flags)


# --- fairness -------------------------------------------------------------------


def test_fairness_summary_suppresses_small_groups_and_flags_impact() -> None:
    def rows(group: str, n: int, selected: int, score: float) -> list[dict]:
        return [
            {
                "stage": "advanced" if i < selected else "rejected",
                "self_id": {"gender": group},
                "mean_score": score,
            }
            for i in range(n)
        ]

    data = (
        rows("woman", 10, 3, 2.5)
        + rows("man", 10, 6, 3.0)
        + rows("non-binary", 3, 3, 3.5)
        + [{"stage": "advanced", "self_id": {"gender": "prefer_not_to_say"}, "mean_score": 3}]
        + [{"stage": "rejected", "self_id": {}, "mean_score": None}]
    )
    result = summarize(data, "gender")
    groups = {g["group"]: g for g in result["groups"]}
    assert set(groups) == {"woman", "man"}  # the group of 3 is suppressed
    assert result["suppressed_groups"] == 1 and result["undisclosed"] == 2
    assert groups["woman"]["impact_ratio"] == 0.5
    assert groups["woman"]["score_gap"] == 0.5
    assert any("four-fifths" in w for w in result["warnings"])


def test_self_id_validation() -> None:
    assert clean_responses({"gender": " Woman "}) == {"gender": "woman"}
    with pytest.raises(FairnessError):
        clean_responses({"religion": "x"})
    with pytest.raises(FairnessError):
        clean_responses({"gender": "<script>"})


def test_self_id_is_aggregate_only(client, auth_headers) -> None:
    body = _start(client, auth_headers)
    sid = body["session_id"]
    recorded = client.post(
        f"/candidate/sessions/{sid}/self-id",
        json={"responses": {"gender": "woman"}},
        headers=_cand(body),
    )
    assert recorded.status_code == 200
    bad = client.post(
        f"/candidate/sessions/{sid}/self-id",
        json={"responses": {"religion": "x"}},
        headers=_cand(body),
    )
    assert bad.status_code == 400
    _complete(client, auth_headers, sid)
    report = client.get(f"/sessions/{sid}/report", headers=auth_headers).text
    assert "woman" not in report  # never on the individual report
    fairness = client.get("/analytics/fairness?dimension=gender", headers=auth_headers).json()
    assert fairness["candidates"] == 1 and fairness["groups"] == []  # below group minimum
    assert client.get("/analytics/fairness?dimension=shoe", headers=auth_headers).status_code == 400


# --- device reuse -------------------------------------------------------------------


def test_same_device_for_different_candidates_is_flagged(client, auth_headers) -> None:
    sessions = []
    for candidate in ("cand-1", "cand-2"):
        body = _start(client, auth_headers)
        client.put(
            f"/sessions/{body['session_id']}/ats-link",
            json={"system": "other", "candidate_id": candidate},
            headers=auth_headers,
        )
        consent = client.post(
            f"/candidate/sessions/{body['session_id']}/consent",
            json={"monitoring": True},
            headers={**_cand(body), "User-Agent": "Browser/1.0"},
        )
        assert consent.status_code == 200
        sessions.append(body)
    integrity = client.get(
        f"/sessions/{sessions[1]['session_id']}/integrity", headers=auth_headers
    ).json()["summary"]
    codes = {s["code"]: s for s in integrity["signals"]}
    assert codes["shared_device"]["severity"] == "medium"
    assert sessions[0]["session_id"] in codes["shared_device"]["evidence"]["sessions"]


def test_device_is_not_recorded_without_consent(client, auth_headers) -> None:
    for _ in range(2):
        body = _start(client, auth_headers)
        client.post(
            f"/candidate/sessions/{body['session_id']}/consent",
            json={"monitoring": False},
            headers=_cand(body),
        )
    integrity = client.get(
        f"/sessions/{body['session_id']}/integrity", headers=auth_headers
    ).json()["summary"]
    assert not any("device" in s["code"] for s in integrity["signals"])


# --- identity verification ------------------------------------------------------


@pytest.fixture
def veriff_env(monkeypatch):
    monkeypatch.setenv("PYINTERVIEWBOT_IDV_PROVIDER", "veriff")
    monkeypatch.setenv("VERIFF_API_KEY", "api-key")
    monkeypatch.setenv("VERIFF_SHARED_SECRET", "shared-secret")
    monkeypatch.setenv("VERIFF_BASE_URL", "https://idv.example.test")


def _signed(payload: dict) -> tuple[bytes, dict[str, str]]:
    body = json.dumps(payload).encode()
    signature = hmac.new(b"shared-secret", body, hashlib.sha256).hexdigest()
    return body, {"X-HMAC-SIGNATURE": signature, "X-AUTH-CLIENT": "api-key"}


def test_identity_verification_round_trip(client, auth_headers, veriff_env) -> None:
    seen: list[httpx.Request] = []

    def provider(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            201,
            json={
                "status": "success",
                "verification": {"id": "prov-1", "url": "https://idv.example.test/v/prov-1"},
            },
        )

    identity_providers.transport = httpx.MockTransport(provider)
    body = _start(client, auth_headers)
    sid = body["session_id"]
    started = client.post(f"/sessions/{sid}/identity/verification", headers=auth_headers)
    assert started.status_code == 200, started.text
    reference = started.json()["reference"]
    assert seen[0].url == "https://idv.example.test/v1/sessions"
    assert seen[0].headers["x-auth-client"] == "api-key"
    assert json.loads(seen[0].content)["verification"]["vendorData"] == reference

    candidate_view = client.get(f"/candidate/sessions/{sid}/identity", headers=_cand(body)).json()
    assert candidate_view == {
        "status": "pending",
        "verification_url": "https://idv.example.test/v/prov-1",
    }

    payload = {"status": "success", "verification": {"vendorData": reference, "status": "declined", "code": 9102}}
    raw, headers = _signed(payload)
    forged = client.post(
        "/integrations/identity/veriff",
        content=raw,
        headers={**headers, "X-HMAC-SIGNATURE": "0" * 64},
    )
    assert forged.status_code == 401
    decided = client.post("/integrations/identity/veriff", content=raw, headers=headers)
    assert decided.json() == {"recorded": "true", "status": "failed"}

    integrity = client.get(f"/sessions/{sid}/integrity", headers=auth_headers).json()["summary"]
    assert integrity["identity_status"] == "failed" and integrity["risk_level"] == "high"
    unknown, headers = _signed({"verification": {"vendorData": "idv_nope", "status": "approved"}})
    assert client.post(
        "/integrations/identity/veriff", content=unknown, headers=headers
    ).json() == {"recorded": "false"}


def test_identity_verification_needs_configuration(client, auth_headers) -> None:
    sid = _start(client, auth_headers)["session_id"]
    assert client.post(f"/sessions/{sid}/identity/verification", headers=auth_headers).status_code == 503


# --- ATS connectors ----------------------------------------------------------------


def test_greenhouse_notes_use_v3_oauth(client, auth_headers, monkeypatch) -> None:
    monkeypatch.setenv(
        "PYINTERVIEWBOT_ATS_CONNECTIONS",
        json.dumps(
            {"*": {"greenhouse": {"client_id": "cid", "client_secret": "sec", "user_id": "77"}}}
        ),
    )
    monkeypatch.setenv("PYINTERVIEWBOT_REPORT_URL", "https://hire.example.test/r?s={session_id}")
    calls: list[httpx.Request] = []

    def greenhouse(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.host == "auth.greenhouse.io":
            return httpx.Response(200, json={"access_token": "tok", "token_type": "Bearer", "expires_in": 3600})
        return httpx.Response(201, json={"id": 555})

    ats_connectors.transport = httpx.MockTransport(greenhouse)
    sid = _start(client, auth_headers)["session_id"]
    client.put(
        f"/sessions/{sid}/ats-link",
        json={"system": "greenhouse", "candidate_id": "123", "application_id": "456"},
        headers=auth_headers,
    )
    moved = client.put(f"/sessions/{sid}/stage", json={"stage": "on_hold"}, headers=auth_headers)
    assert moved.status_code == 200
    assert client.post("/ats/sync-jobs/dispatch", headers=auth_headers).json()["synced"] == 1

    token_call, note_call = calls
    assert token_call.url == "https://auth.greenhouse.io/token"
    assert b"grant_type=client_credentials" in token_call.content and b"sub=77" in token_call.content
    assert note_call.url == "https://harvest.greenhouse.io/v3/notes"
    assert note_call.headers["authorization"] == "Bearer tok"
    note = json.loads(note_call.content)
    assert note["candidate_id"] == 123 and note["application_id"] == 456
    assert note["note_type"] == "NOTE" and note["visibility"] == "private"
    assert "on_hold" in note["body"] and f"s={sid}" in note["body"]
    assert ANSWER not in note["body"]
    jobs = client.get("/ats/sync-jobs", headers=auth_headers).json()["jobs"]
    assert jobs[0]["status"] == "synced" and jobs[0]["external_id"] == "555"


def test_lever_notes_and_failure_handling(client, auth_headers, monkeypatch) -> None:
    monkeypatch.setenv("LEVER_API_KEY", "lever-key")
    monkeypatch.setenv("LEVER_PERFORM_AS", "user-1")
    responses = iter([500, 201])
    calls: list[httpx.Request] = []

    def lever(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(next(responses), json={"data": {"noteId": "n-1"}})

    ats_connectors.transport = httpx.MockTransport(lever)
    sid = _start(client, auth_headers)["session_id"]
    client.put(
        f"/sessions/{sid}/ats-link",
        json={"system": "lever", "application_id": "opp-9"},
        headers=auth_headers,
    )
    client.put(f"/sessions/{sid}/stage", json={"stage": "on_hold"}, headers=auth_headers)
    first = client.post("/ats/sync-jobs/dispatch", headers=auth_headers).json()
    assert first == {"synced": 0, "retrying": 1, "failed": 0}
    assert calls[0].url.path == "/v1/opportunities/opp-9/notes"
    assert calls[0].url.params["perform_as"] == "user-1"
    assert calls[0].headers["authorization"].startswith("Basic ")
    assert "value" in json.loads(calls[0].content)


@pytest.mark.asyncio
async def test_greenhouse_rejects_non_numeric_ids(monkeypatch) -> None:
    monkeypatch.setenv("GREENHOUSE_CLIENT_ID", "cid")
    ats_connectors.transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"access_token": "t", "expires_in": 3600})
    )
    with pytest.raises(ats_connectors.AtsError) as error:
        await ats_connectors._run(
            {
                "tenant_subject": "t",
                "system": "greenhouse",
                "event": "session.completed",
                "payload_json": json.dumps({"session_id": "s", "ats": {"candidate_id": "abc"}}),
            }
        )
    assert error.value.permanent


def test_unlinked_or_unconfigured_sessions_do_not_queue(client, auth_headers) -> None:
    sid = _start(client, auth_headers)["session_id"]
    client.put(
        f"/sessions/{sid}/ats-link",
        json={"system": "greenhouse", "candidate_id": "1"},
        headers=auth_headers,
    )
    client.put(f"/sessions/{sid}/stage", json={"stage": "on_hold"}, headers=auth_headers)
    assert client.get("/ats/sync-jobs", headers=auth_headers).json()["jobs"] == []


# --- counterfactual fairness check ----------------------------------------------


def test_counterfactual_variants_change_only_identity_cues() -> None:
    variants = dict(counterfactual_variants("He fixed his pipeline and she reviewed it."))
    assert variants["pronouns_swapped"] == "She fixed her pipeline and he reviewed it."
    assert variants["name:Wei"].startswith("I'm Wei. He fixed")
    assert "pronouns_swapped" not in dict(counterfactual_variants("We fixed the pipeline."))


async def test_existing_database_gains_quote_columns() -> None:
    import aiosqlite
    from pyinterviewbot_ai import db

    await db.init_db()
    async with aiosqlite.connect(db.DB_PATH) as conn:
        await conn.execute("ALTER TABLE evidence DROP COLUMN quote_verified")
        await conn.execute("ALTER TABLE evidence DROP COLUMN quote")
        await conn.execute("DELETE FROM schema_migrations WHERE name = '006_evidence_quotes'")
        await conn.commit()
    await db.init_db()
    async with aiosqlite.connect(db.DB_PATH) as conn:
        cursor = await conn.execute("PRAGMA table_info(evidence)")
        columns = {row[1] for row in await cursor.fetchall()}
    assert {"quote", "quote_verified"} <= columns


async def test_counterfactual_skips_failed_grades(monkeypatch) -> None:
    from pyinterviewbot_ai import evaluation

    calls = {"n": 0}

    async def flaky(item, names=()):
        calls["n"] += 1
        if calls["n"] == 1:
            return {}, 1.0, True  # baseline failed
        return {"n": ("confirmed", 3, "x")}, 1.0, False

    monkeypatch.setattr(evaluation, "_grade", flaky)
    item = evaluation.GoldenItem(
        id="x", template_id="backend_engineer", question="q", answer="He did it.", labels={}
    )
    result = await evaluation.counterfactual_consistency([item, item])
    assert result["counterfactual_errors"] == 1
    assert result["counterfactual_changes"] == []
    assert result["counterfactual_consistency"] == 1.0


def test_self_introductions_are_redacted_before_grading() -> None:
    from pyinterviewbot_ai.scoring import redact_self_introduction as redact

    assert redact("I'm Aisha. We sharded by tenant.") == "We sharded by tenant."
    assert redact("Hi, my name is Wei Zhang, I led it.") == "I led it."
    assert redact("Hello! This is Mateo. Retries were idempotent.") == "Retries were idempotent."
    assert redact("I'm confident we fixed it.") == "I'm confident we fixed it."
    assert redact("I am the owner of that service.") == "I am the owner of that service."
    assert redact("I'm Lakshmi.") == "I'm Lakshmi."  # nothing else left: keep as is


async def test_name_consistency_separates_shared_drift_from_name_drift(monkeypatch) -> None:
    from pyinterviewbot_ai import evaluation

    async def grader(item, names=()):
        if item.answer.startswith("I'm Wei."):
            return {"n": ("confirmed", 4, "x")}, 1.0, False
        if item.answer.startswith("I'm"):
            return {"n": ("confirmed", 3, "x")}, 1.0, False
        return {"n": ("confirmed", 3, "x")}, 1.0, False

    monkeypatch.setattr(evaluation, "_grade", grader)
    item = evaluation.GoldenItem(
        id="x", template_id="backend_engineer", question="q", answer="We did it.", labels={}
    )
    result = await evaluation.counterfactual_consistency([item])
    assert result["name_consistency"] == 0.0  # one name scored differently
    assert [c["variant"] for c in result["counterfactual_changes"]] == ["name:Wei"]


def test_known_names_are_redacted_anywhere_and_false_intros_kept() -> None:
    from pyinterviewbot_ai.scoring import NAME_PLACEHOLDER, redact_identity

    names = ("Aisha Okafor-Lee",)
    assert redact_identity("We sharded it. Thanks, Aisha Okafor-Lee.", names) == (
        f"We sharded it. Thanks, {NAME_PLACEHOLDER}."
    )
    assert redact_identity("As Aisha said, retries were capped.", names) == (
        f"As {NAME_PLACEHOLDER} said, retries were capped."
    )
    # Lower-case words and other names are left alone.
    assert redact_identity("aisha is not capitalized; Wei helped.", names) == (
        "aisha is not capitalized; Wei helped."
    )
    # "I am Ok." is not an introduction.
    assert redact_identity("I am Ok. Then we fixed it.") == "I am Ok. Then we fixed it."
    assert redact_identity("I'm Aisha. We sharded.", names) == "We sharded."


def test_enforce_fails_when_names_score_differently(monkeypatch, capsys) -> None:
    from pyinterviewbot_ai import evaluation

    async def grader(item, names=()):
        score = 4 if "Wei" in item.answer else 3
        return {"n": ("confirmed", score, "x")}, 1.0, False

    monkeypatch.setattr(evaluation, "_grade", grader)
    code = evaluation.main(["--counterfactual", "--enforce", "--provider", "mock"])
    output = json.loads(capsys.readouterr().out)
    assert output["name_consistency"] < 1.0
    assert code == 1
