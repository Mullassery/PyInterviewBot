"""Coding assessments, integrity, pipeline stages, webhooks, screening, JD drafts."""

from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from pyinterviewbot_ai import code_runner, webhooks
from pyinterviewbot_ai.coding_tasks import BACKEND_RETRY_TASK, DATA_QUALITY_SQL_TASK
from pyinterviewbot_ai.integrity import event_signals, shared_answer_signals
from pyinterviewbot_ai.models import TranscriptSegment
from pyinterviewbot_ai.workflow_models import WorkflowArtifact, content_hash_for

GOOD_PY = (
    "def solve(events):\n"
    "    seen, total = set(), 0\n"
    "    for e in events:\n"
    "        if e['id'] not in seen:\n"
    "            seen.add(e['id'])\n"
    "            total += e['amount']\n"
    "    return total\n"
)
GOOD_SQL = (
    "SELECT order_id, (strftime('%s', loaded_at) - strftime('%s', created_at)) / 60 "
    "AS delay_minutes FROM orders WHERE (strftime('%s', loaded_at) - "
    "strftime('%s', created_at)) / 60 > 60 ORDER BY delay_minutes DESC"
)
LONG_ANSWER = (
    "We partitioned the topic by account id so ordering held per account, used an outbox "
    "table so the database write and the event publish could never diverge, and replayed "
    "from committed offsets after every incident to rebuild state safely."
)


@pytest.fixture(autouse=True)
def manual_webhooks(monkeypatch):
    monkeypatch.setenv("PYINTERVIEWBOT_WEBHOOK_DISPATCH", "manual")
    monkeypatch.setenv("PYINTERVIEWBOT_ALLOW_INSECURE_WEBHOOKS", "1")
    yield
    webhooks.transport = None


@pytest.fixture
def unsafe_runner(monkeypatch):
    monkeypatch.setenv("PYINTERVIEWBOT_CODE_RUNNER", "subprocess")
    monkeypatch.setenv("PYINTERVIEWBOT_ALLOW_UNSAFE_LOCAL_RUNNER", "1")


def _start(client: TestClient, headers, template_id="backend_engineer") -> dict:
    response = client.post("/sessions", json={"template_id": template_id}, headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["candidate_token"]
    return body


def _cand(body: dict) -> dict[str, str]:
    return {"X-Candidate-Token": body["candidate_token"]}


# --- candidate token scope --------------------------------------------------


def test_candidate_token_is_scoped(client: TestClient, auth_headers) -> None:
    body = _start(client, auth_headers)
    sid = body["session_id"]
    other = _start(client, auth_headers)
    assert client.get(f"/candidate/sessions/{sid}/coding-tasks").status_code == 403
    assert (
        client.get(f"/candidate/sessions/{sid}/coding-tasks", headers=_cand(other)).status_code
        == 403
    )
    assert (
        client.get(f"/candidate/sessions/{sid}/coding-tasks", headers=_cand(body)).status_code
        == 200
    )
    # The candidate token cannot read recruiter data or take turns.
    assert client.get(f"/sessions/{sid}/report", headers=_cand(body)).status_code in (401, 403)
    turn = client.post(
        f"/sessions/{sid}/turn", json={"transcript": "hi"}, headers=_cand(body)
    )
    assert turn.status_code in (401, 403)


# --- coding assessments ----------------------------------------------------


def test_candidate_view_hides_expected_and_hidden_inputs(client, auth_headers) -> None:
    body = _start(client, auth_headers)
    tasks = client.get(
        f"/candidate/sessions/{body['session_id']}/coding-tasks", headers=_cand(body)
    ).json()["tasks"]
    task = tasks[0]
    assert task["id"] == "dedupe_events"
    assert task["hidden_test_count"] == 2
    assert all("expected" not in case for case in task["visible_tests"])
    assert '"amount": 99' not in json.dumps(task)  # hidden test input
    assert task["available"] is False  # Python runner disabled by default


def test_python_disabled_by_default_returns_503(client, auth_headers) -> None:
    body = _start(client, auth_headers)
    response = client.post(
        f"/candidate/sessions/{body['session_id']}/coding-tasks/dedupe_events/submissions",
        json={"code": GOOD_PY},
        headers=_cand(body),
    )
    assert response.status_code == 503


def test_subprocess_runner_requires_explicit_unsafe_opt_in(monkeypatch) -> None:
    monkeypatch.setenv("PYINTERVIEWBOT_CODE_RUNNER", "subprocess")
    monkeypatch.delenv("PYINTERVIEWBOT_ALLOW_UNSAFE_LOCAL_RUNNER", raising=False)
    with pytest.raises(code_runner.RunnerUnavailableError):
        code_runner.python_backend()


def test_python_submission_scores_and_records_evidence(
    client, auth_headers, unsafe_runner
) -> None:
    body = _start(client, auth_headers)
    sid = body["session_id"]
    url = f"/candidate/sessions/{sid}/coding-tasks/dedupe_events/submissions"
    partial = client.post(
        url, json={"code": "def solve(e):\n    return sum(x['amount'] for x in e)\n"},
        headers=_cand(body),
    ).json()
    assert (partial["passed"], partial["total"]) == (2, 4)
    assert all("expected" not in test for test in partial["visible_tests"])

    full = client.post(url, json={"code": GOOD_PY}, headers=_cand(body)).json()
    assert (full["passed"], full["hidden_passed"], full["hidden_total"]) == (4, 2, 2)

    report = client.get(f"/sessions/{sid}/report", headers=auth_headers).json()
    coding = report["coding_results"][0]
    assert (coding["attempts"], coding["passed"], coding["total"]) == (2, 4, 4)
    node = next(n for n in report["node_assessments"] if n["node"] == "failure_handling")
    assert node["score"] == 4 and node["confidence"] == "high"
    assert node["citations"][-1]["graded_by"] == "code_tests"
    assert node["citations"][-1]["note_is_model_inference"] is False
    assert report["grading_methods"]["code_tests"] == 2

    recruiter = client.get(f"/sessions/{sid}/coding", headers=auth_headers).json()
    assert recruiter["submissions"][-1]["code"] == GOOD_PY


async def test_runner_catches_errors_and_timeouts(unsafe_runner) -> None:
    syntax = await code_runner.run_submission(BACKEND_RETRY_TASK, "def solve(")
    assert syntax.compile_error and syntax.passed == 0
    task = BACKEND_RETRY_TASK.model_copy(update={"time_limit_s": 1.0})
    looping = await code_runner.run_submission(task, "def solve(e):\n    while True:\n        pass\n")
    assert looping.timed_out and looping.passed == 0
    missing = await code_runner.run_submission(BACKEND_RETRY_TASK, "x = 1\n")
    assert "not defined" in (missing.compile_error or "")


async def test_sql_runner_is_read_only_and_bounded() -> None:
    ok = await code_runner.run_submission(DATA_QUALITY_SQL_TASK, GOOD_SQL)
    assert ok.passed == ok.total == 2
    wrong_order = await code_runner.run_submission(
        DATA_QUALITY_SQL_TASK, GOOD_SQL.replace("DESC", "ASC")
    )
    assert (wrong_order.passed, wrong_order.total) == (1, 2)
    for hostile in (
        "DROP TABLE orders",
        "ATTACH DATABASE 'x.db' AS x",
        "PRAGMA table_info(orders)",
        "SELECT 1; DELETE FROM orders",
    ):
        result = await code_runner.run_submission(DATA_QUALITY_SQL_TASK, hostile)
        assert result.passed == 0 and result.compile_error, hostile
    task = DATA_QUALITY_SQL_TASK.model_copy(update={"time_limit_s": 0.5})
    runaway = await code_runner.run_submission(
        task,
        "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) "
        "SELECT count(*) FROM c",
    )
    assert runaway.timed_out


def test_sql_submission_end_to_end_and_submission_cap(client, auth_headers, monkeypatch) -> None:
    from pyinterviewbot_ai import assessments

    monkeypatch.setattr(assessments, "MAX_SUBMISSIONS_PER_TASK", 2)
    body = _start(client, auth_headers, "data_engineer")
    url = f"/candidate/sessions/{body['session_id']}/coding-tasks/late_orders/submissions"
    first = client.post(url, json={"code": GOOD_SQL}, headers=_cand(body))
    assert first.status_code == 200 and first.json()["passed"] == 2
    assert client.post(url, json={"code": GOOD_SQL}, headers=_cand(body)).status_code == 200
    assert client.post(url, json={"code": GOOD_SQL}, headers=_cand(body)).status_code == 429


# --- integrity ------------------------------------------------------------


def test_integrity_requires_consent_and_surfaces_signals(client, auth_headers) -> None:
    body = _start(client, auth_headers)
    sid = body["session_id"]
    events_url = f"/candidate/sessions/{sid}/integrity/events"
    batch = {
        "events": [
            {"kind": "tab_hidden", "at": 1},
            {"kind": "tab_visible", "at": 2, "duration_ms": 70_000},
            {"kind": "code_paste", "chars": 900},
            {"kind": "multiple_displays", "count": 2},
        ]
    }
    assert client.post(events_url, json=batch, headers=_cand(body)).status_code == 409

    report = client.get(f"/sessions/{sid}/report", headers=auth_headers).json()
    assert report["integrity"]["monitoring_consented"] is None
    assert report["integrity"]["risk_level"] == "none"

    client.post(
        f"/candidate/sessions/{sid}/consent", json={"monitoring": True}, headers=_cand(body)
    )
    accepted = client.post(events_url, json=batch, headers=_cand(body))
    assert accepted.json() == {"accepted": 4}
    bad = client.post(events_url, json={"events": [{"kind": "keystrokes"}]}, headers=_cand(body))
    assert bad.status_code == 422

    integrity = client.get(f"/sessions/{sid}/integrity", headers=auth_headers).json()
    codes = {s["code"]: s["severity"] for s in integrity["summary"]["signals"]}
    assert codes == {
        "tab_switching": "medium",
        "large_code_paste": "medium",
        "multiple_displays": "low",
    }
    assert integrity["summary"]["risk_level"] == "medium"
    report = client.get(f"/sessions/{sid}/report", headers=auth_headers).json()
    integrity_flags = [f for f in report["red_flags"] if f["source"] == "integrity"]
    assert {f["code"] for f in integrity_flags} == {
        "integrity_tab_switching",
        "integrity_large_code_paste",
        "integrity_multiple_displays",
    }


def test_identity_failure_is_high_risk(client, auth_headers) -> None:
    sid = _start(client, auth_headers)["session_id"]
    response = client.post(
        f"/sessions/{sid}/identity",
        json={"provider": "idv-vendor", "status": "failed", "reference": "chk_1"},
        headers=auth_headers,
    )
    assert response.status_code == 200
    summary = client.get(f"/sessions/{sid}/integrity", headers=auth_headers).json()["summary"]
    assert summary["identity_status"] == "failed"
    assert summary["risk_level"] == "high"


def test_signal_thresholds() -> None:
    assert event_signals([{"kind": "tab_hidden", "detail": {}}])[0].severity == "low"
    assert event_signals([{"kind": "code_paste", "detail": {"chars": 50}}]) == []
    assert event_signals([]) == []


def test_shared_answer_detection() -> None:
    mine = [TranscriptSegment(turn_number=2, speaker="candidate", text=LONG_ANSWER)]
    copied = [("other-session", 3, LONG_ANSWER.replace("safely", "carefully"))]
    signals = shared_answer_signals(mine, copied)
    assert signals and signals[0].evidence["matching_session"] == "other-session"
    unrelated = [("s", 1, "I built a React dashboard with accessibility audits " * 4)]
    assert shared_answer_signals(mine, unrelated) == []
    assert shared_answer_signals(
        [TranscriptSegment(turn_number=1, speaker="candidate", text="short answer")], copied
    ) == []


# --- pipeline -------------------------------------------------------------


def test_pipeline_stages_are_human_decisions(client, auth_headers) -> None:
    sid = _start(client, auth_headers)["session_id"]
    stage = client.get(f"/sessions/{sid}/stage", headers=auth_headers).json()
    assert stage["stage"] == "in_progress"
    # Decision stages are not reachable before the interview completes...
    blocked = client.put(f"/sessions/{sid}/stage", json={"stage": "advanced"}, headers=auth_headers)
    assert blocked.status_code == 409
    # ...and system stages cannot be set by hand.
    manual = client.put(f"/sessions/{sid}/stage", json={"stage": "completed"}, headers=auth_headers)
    assert manual.status_code == 409

    for _ in range(3):
        client.post(f"/sessions/{sid}/turn", json={"transcript": LONG_ANSWER}, headers=auth_headers)
    stage = client.get(f"/sessions/{sid}/stage", headers=auth_headers).json()
    assert stage["stage"] == "completed"
    assert "rejected" in stage["allowed_next"] and "completed" not in stage["allowed_next"]

    moved = client.put(
        f"/sessions/{sid}/stage",
        json={"stage": "under_review", "note": "strong coding"},
        headers=auth_headers,
    )
    assert moved.json() == {"stage": "under_review"}
    history = client.get(f"/sessions/{sid}/stage", headers=auth_headers).json()["history"]
    assert [(h["to_stage"], h["actor"]) for h in history] == [
        ("completed", "system"),
        ("under_review", "test-tenant"),
    ]


# --- webhooks -------------------------------------------------------------


def test_webhook_lifecycle_signing_and_retry(client, auth_headers) -> None:
    received: list[httpx.Request] = []
    responses = iter([503, 200, 200, 200, 200, 200])

    def handler(request: httpx.Request) -> httpx.Response:
        received.append(request)
        return httpx.Response(next(responses))

    webhooks.transport = httpx.MockTransport(handler)
    created = client.post(
        "/webhooks",
        json={"url": "http://ats.example/hook", "events": ["session.completed", "candidate.stage_changed"]},
        headers=auth_headers,
    ).json()
    secret = created["secret"]
    assert secret.startswith("whsec_")
    listed = client.get("/webhooks", headers=auth_headers).json()
    assert "secret" not in listed[0]

    sid = _start(client, auth_headers)["session_id"]
    client.put(
        f"/sessions/{sid}/ats-link",
        json={"system": "greenhouse", "candidate_id": "c-9", "application_id": "a-7"},
        headers=auth_headers,
    )
    for _ in range(3):
        client.post(f"/sessions/{sid}/turn", json={"transcript": LONG_ANSWER}, headers=auth_headers)

    first = client.post("/webhooks/deliveries/dispatch", headers=auth_headers).json()
    assert first == {"delivered": 1, "retrying": 1, "failed": 0}

    request = received[0]
    body = request.content
    assert webhooks.verify(secret, request.headers["x-pyinterviewbot-signature"], body)
    assert not webhooks.verify("wrong", request.headers["x-pyinterviewbot-signature"], body)
    payloads = [json.loads(r.content) for r in received]
    events = sorted(p["event"] for p in payloads)
    assert events == ["candidate.stage_changed", "session.completed"]
    for payload in payloads:
        assert payload["data"]["ats"] == {
            "system": "greenhouse",
            "candidate_id": "c-9",
            "application_id": "a-7",
        }
        assert "transcript" not in json.dumps(payload)

    deliveries = client.get("/webhooks/deliveries", headers=auth_headers).json()
    assert sorted(d["status"] for d in deliveries) == ["delivered", "pending"]
    retrying = next(d for d in deliveries if d["status"] == "pending")
    assert retrying["attempts"] == 1 and retrying["response_status"] == 503


def test_webhook_target_validation(monkeypatch) -> None:
    monkeypatch.delenv("PYINTERVIEWBOT_ALLOW_INSECURE_WEBHOOKS", raising=False)
    for url in (
        "http://example.com/hook",
        "https://127.0.0.1/hook",
        "https://localhost/hook",
        "https://user:pw@example.com/hook",
        "ftp://example.com",
    ):
        with pytest.raises(webhooks.WebhookError):
            webhooks.validate_target(url)


def test_webhook_rejects_unknown_events(client, auth_headers) -> None:
    response = client.post(
        "/webhooks", json={"url": "http://x.example/h", "events": ["everything"]},
        headers=auth_headers,
    )
    assert response.status_code == 400


# --- screening and JD drafts ----------------------------------------------

JD = (
    "We are hiring a senior data engineer to own Airflow and dbt pipelines, Kafka ingestion "
    "and distributed processing, with strong data quality practices."
)
RESUME = (
    "Built Airflow DAGs and dbt models for the finance warehouse with schema tests. "
    "Designed React dashboards for operations."
)


def test_resume_screening_is_evidence_based(client, auth_headers) -> None:
    result = client.post(
        "/screening/resume",
        json={"job_description": JD, "resume_text": RESUME},
        headers=auth_headers,
    ).json()
    assert result["decision_support_only"] is True
    matched = {m["competency"]: m for m in result["matched"]}
    assert "data_engineering" in matched
    assert "Airflow" in matched["data_engineering"]["resume_evidence"]
    assert {m["competency"] for m in result["not_found_in_resume"]} == {"distributed_systems"}
    assert result["suggested_template_id"] == "data_engineer"
    assert "frontend" in result["additional_resume_competencies"]
    assert "score" not in json.dumps({k: v for k, v in result.items() if k != "note"})


def test_jd_template_draft_goes_through_workflow_approval(client, auth_headers) -> None:
    response = client.post(
        "/templates/drafts/from-jd",
        json={"job_description": JD, "role": "Senior Data Engineer", "create_workflow": True},
        headers=auth_headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    template = body["template"]
    assert template["id"].startswith("jd_") and body["requires_approval"] is True
    assert {n["id"] for n in template["nodes"]} == {"data_engineering", "distributed_systems"}
    assert {t["node"] for t in template["coding_tasks"]} == {
        "data_engineering",
        "distributed_systems",
    }

    workflow_id = body["workflow_id"]
    version = client.post(f"/workflows/{workflow_id}/versions", headers=auth_headers)
    assert version.status_code == 200, version.text
    artifact = version.json()["artifact"]
    assert artifact["interview_template"]["id"] == template["id"]
    deploy = client.post(
        f"/workflows/{workflow_id}/versions/1/sandbox/deploy", headers=auth_headers
    )
    assert deploy.status_code == 200, deploy.text
    run = client.post(
        f"/workflows/{workflow_id}/versions/1/tests",
        json={"deployment_id": deploy.json()["deployment_id"]},
        headers=auth_headers,
    )
    assert run.status_code == 200, run.text
    run_body = run.json()
    suites = next(v for k, v in run_body.items() if isinstance(v, list) and v and "name" in v[0])
    checks = {c["name"]: c["passed"] for c in suites}
    assert checks["template_pinning"] is True, suites
    assert all(checks.values()), suites


def test_jd_without_known_skills_is_rejected(client, auth_headers) -> None:
    response = client.post(
        "/templates/drafts/from-jd",
        json={"job_description": "We need a cheerful barista for weekend shifts downtown."},
        headers=auth_headers,
    )
    assert response.status_code == 422


def test_custom_template_cannot_shadow_builtin(client, auth_headers) -> None:
    draft = client.post(
        "/templates/drafts/from-jd", json={"job_description": JD}, headers=auth_headers
    ).json()["template"]
    draft["id"] = "backend_engineer"
    response = client.post(
        "/workflows",
        json={"name": "x", "template_id": "backend_engineer", "custom_template": draft},
        headers=auth_headers,
    )
    assert response.status_code == 400


def test_existing_artifact_hashes_unchanged_without_coding_tasks() -> None:
    from pyinterviewbot_ai.workflow_models import TemplateSnapshot

    snapshot = TemplateSnapshot(
        id="rag_architect", version=1, title="t", role="r", competency="c",
        description="d", nodes=(), question_bank=(), max_turns=6,
        system_prompt="p", evaluation_notes="",
    )
    artifact = WorkflowArtifact(
        workflow_id="00000000-0000-0000-0000-000000000001", version=1,
        owner_subject="o", name="n", interview_template=snapshot,
        runtime={"capabilities": ["llm"]}, security={},
    )
    payload = json.loads(
        json.dumps(artifact.model_dump(mode="json"))
    )
    assert "coding_tasks" in payload["interview_template"]
    from pyinterviewbot_ai.workflow_models import canonical_payload

    assert "coding_tasks" not in canonical_payload(artifact)["interview_template"]
    assert len(content_hash_for(artifact)) == 64


async def test_timeout_also_stops_processes_the_code_started(unsafe_runner, tmp_path) -> None:
    marker = tmp_path / "grandchild-survived"
    code = (
        "import subprocess, sys\n"
        "subprocess.Popen([sys.executable, '-c', "
        f"\"import time, pathlib; time.sleep(2); pathlib.Path({str(marker)!r}).write_text('x')\"])\n"
        "def solve(e):\n    while True:\n        pass\n"
    )
    task = BACKEND_RETRY_TASK.model_copy(update={"time_limit_s": 1.0})
    result = await code_runner.run_submission(task, code)
    assert result.timed_out
    await asyncio.sleep(2.5)
    assert not marker.exists()


async def test_endless_output_is_cut_off_without_waiting_for_the_timeout(unsafe_runner) -> None:
    task = BACKEND_RETRY_TASK.model_copy(update={"time_limit_s": 8.0})
    code = "import sys\nwhile True:\n    sys.__stdout__.write('x' * 65536)\n"
    started = time.monotonic()
    result = await code_runner.run_submission(task, code)
    assert time.monotonic() - started < 6
    assert not result.timed_out
    assert result.compile_error  # no result line within the cap


async def test_docker_timeout_kills_the_named_container(monkeypatch, tmp_path) -> None:
    log = tmp_path / "docker.log"
    fake = tmp_path / "docker"
    fake.write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> {log}\n'
        f'if [ "$1" = run ]; then echo $$ > {tmp_path}/pid; exec sleep 30; fi\n'
        f'if [ "$1" = kill ]; then kill "$(cat {tmp_path}/pid)"; fi\n'
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PYINTERVIEWBOT_CODE_RUNNER", "docker")
    monkeypatch.setenv("PYINTERVIEWBOT_DOCKER_BIN", str(fake))
    monkeypatch.setattr(code_runner, "DOCKER_START_ALLOWANCE_S", 0.0)
    task = BACKEND_RETRY_TASK.model_copy(update={"time_limit_s": 0.5})
    result = await code_runner.run_submission(task, "def solve(e):\n    return 1\n")
    assert result.timed_out
    lines = log.read_text().splitlines()
    # The timeout may fire before the fake client has logged its own start.
    (run_line,) = [line for line in lines if line.startswith("run ")]
    name = next(a.split("=", 1)[1] for a in run_line.split() if a.startswith("--name="))
    assert f"kill {name}" in lines
