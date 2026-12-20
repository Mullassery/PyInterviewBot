#!/usr/bin/env python3
"""Run the real gateway and ai-service against a simulated Microsoft Graph.

Schedules a Teams interview, records consent, moves the meeting into the past
through a Graph webhook, and checks that the transcript reaches the report.
Nothing here talks to Microsoft. Build the gateway first:

    cargo build -p gateway && ai-service/.venv/bin/python scripts/teams_simulation.py
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent.parent
ANSWER = (
    "We used hybrid retrieval with BM25 and embeddings, then a cross-encoder reranker, "
    "and recall improved from 70 to 90 percent."
)
VTT = f"""WEBVTT

00:00:01.000 --> 00:00:04.000
<v Dana Lee>How did you design retrieval?</v>

00:00:05.000 --> 00:00:15.000
<v Priya Shah (Guest)>{ANSWER}</v>
"""
state: dict = {"event": None, "subscriptions": {}, "mail": 0}


def stamp(when: datetime) -> dict:
    return {"dateTime": when.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"}


class Microsoft(BaseHTTPRequestHandler):
    def log_message(self, *_args) -> None:
        pass

    def reply(self, body, status: int = 200, kind: str = "application/json") -> None:
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def handle_any(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        path = unquote(self.path)
        if path.endswith("/oauth2/v2.0/token"):
            return self.reply({"access_token": "simulated", "expires_in": 3600})
        body = json.loads(raw) if raw else {}
        if path.endswith("/subscriptions"):
            sub = f"sub-{len(state['subscriptions'])}"
            state["subscriptions"][body["resource"]] = (sub, body["clientState"])
            return self.reply({"id": sub, "expirationDateTime": body["expirationDateTime"]}, 201)
        if path.endswith("/events"):
            state["event"] = {
                "id": "event-1", "start": body["start"], "end": body["end"],
                "isCancelled": False, "attendees": [],
                "onlineMeeting": {"joinUrl": "https://teams.example/join/1"},
            }
            return self.reply(state["event"], 201)
        if "/events/" in path:
            return self.reply(state["event"])
        if "onlineMeetings?$filter" in path:
            return self.reply({"value": [{"id": "meeting-1"}]})
        start = state["event"]["start"]["dateTime"] + "Z"
        end = state["event"]["end"]["dateTime"] + "Z"
        if "/content" in path:
            return self.reply(VTT, kind="text/vtt")
        if path.endswith("/transcripts"):
            item = {"id": "t1", "createdDateTime": start, "endDateTime": end}
            return self.reply({"value": [item]})
        if path.endswith("/attendanceReports"):
            return self.reply({"value": [{"id": "r1"}]})
        if "/attendanceReports/" in path:
            record = lambda name, email: {  # noqa: E731
                "identity": {"displayName": name}, "emailAddress": email, "role": "Attendee",
                "attendanceIntervals": [{"joinDateTime": start, "leaveDateTime": end}],
            }
            return self.reply({
                "id": "r1", "meetingStartDateTime": start, "meetingEndDateTime": end,
                "attendanceRecords": [
                    record("Dana Lee", "dana@contoso.test"),
                    record("Priya Shah (Guest)", "priya@example.test"),
                ],
            })
        return self.reply({"error": {"code": "NotFound"}}, 404)

    do_GET = do_POST = do_PATCH = do_DELETE = handle_any


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def call(method: str, url: str, body=None, **headers: str):
    request = urllib.request.Request(
        url, method=method, data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json", **headers},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


def wait_for(what: str, check, seconds: float = 40):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if found := check():
                print(f"ok: {what}")
                return found
        except OSError:
            pass
        time.sleep(0.25)
    raise SystemExit(f"FAILED: {what}")


def run(tmp: str, processes: list) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Microsoft)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    microsoft = f"http://127.0.0.1:{server.server_port}"
    ai, gateway = (f"http://127.0.0.1:{free_port()}" for _ in range(2))
    principals = {
        "ai-a": {"subject": "tenant-a", "roles": ["owner"]},
        "ai-b": {"subject": "tenant-b", "roles": ["owner"]},
    }
    connection = {
        "id": "a", "tenant_id": "ms-tenant", "client_id": "app", "client_secret_env": "SIM_SECRET",
        "organizer_user_id": "organizer", "organizer_email": "dana@contoso.test",
        "organizer_name": "Dana Lee", "gateway_api_key_env": "SIM_GATEWAY_KEY",
        "ai_service_api_key_env": "SIM_AI_KEY",
    }
    base = {key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ}
    logs = open(f"{tmp}/services.log", "w")  # noqa: SIM115
    processes.append(subprocess.Popen(
        [str(ROOT / "ai-service/.venv/bin/python"), "-m", "uvicorn", "pyinterviewbot_ai.main:app",
         "--port", ai.rsplit(":", 1)[1]],
        cwd=ROOT / "ai-service", stdout=logs, stderr=logs,
        env={**base, "PYINTERVIEWBOT_DB_PATH": f"{tmp}/ai.db",
             "PYINTERVIEWBOT_PRINCIPALS": json.dumps(principals),
             "PYINTERVIEWBOT_LLM_PROVIDER": "mock", "PYINTERVIEWBOT_ASR_PROVIDER": "mock",
             "PYINTERVIEWBOT_TTS_PROVIDER": "mock"},
    ))
    processes.append(subprocess.Popen(
        [str(ROOT / "target/debug/gateway")], cwd=tmp, stdout=logs, stderr=logs,
        env={**base, "GATEWAY_BIND": gateway.removeprefix("http://"), "AI_SERVICE_URL": ai,
             "TEAMS_CONNECTIONS": json.dumps([connection]), "SIM_SECRET": "simulated-secret",
             "SIM_GATEWAY_KEY": "gateway-a", "SIM_AI_KEY": "ai-a",
             "TEAMS_PUBLIC_BASE_URL": "https://interviews.example",
             "TEAMS_GRAPH_BASE_URL": f"{microsoft}/v1.0", "TEAMS_LOGIN_BASE_URL": microsoft},
    ))
    wait_for("ai-service is up", lambda: call("GET", f"{ai}/health")[0] == 200)
    wait_for("the gateway subscribed to calendar events",
             lambda: "users/organizer/events" in state["subscriptions"])

    teams, auth = f"{gateway}/channels/teams", {"Authorization": "Bearer gateway-a"}
    start = datetime.now(UTC) + timedelta(days=1)
    status, created = call("POST", f"{teams}/meetings", {
        "external_id": "sim-1", "subject": "Simulated interview",
        "start": start.isoformat(), "end": (start + timedelta(minutes=30)).isoformat(),
        "candidate": {"email": "priya@example.test", "name": "Priya Shah"},
        "template_id": "rag_architect",
    }, **auth)
    assert status == 201, created
    interview = f"{teams}/interviews/{created['id']}"
    assert call("GET", interview)[0] == 401
    assert call("PUT", f"{interview}/consent", {"granted": True}, **auth)[0] == 200

    past = datetime.now(UTC) - timedelta(hours=1)
    state["event"]["start"], state["event"]["end"] = stamp(past), stamp(past + timedelta(minutes=30))
    sub, client_state = state["subscriptions"]["users/organizer/events"]
    status, _ = call("POST", f"{teams}/notifications/a", {"value": [{
        "subscriptionId": sub, "clientState": client_state, "tenantId": "ms-tenant",
        "resourceData": {"id": "event-1"},
    }]})
    assert status == 202

    report_url = f"{ai}/sessions/{created['session_id']}/report"

    def scored():
        report = call("GET", report_url, **{"X-API-Key": "ai-a"})[1]
        return report if report["observed"]["status"] == "scored" else None

    report = wait_for("the transcript was delivered and graded", scored)
    cited = [c for node in report["node_assessments"] for c in node["citations"]]
    assert cited, "no evidence"
    for citation in cited:
        assert citation["quote"] in ANSWER
        assert citation["question"] == "How did you design retrieval?"
        assert citation["meeting_source"]["start_ms"] == 5_000
        assert citation["meeting_source"]["speaker_confidence"] == "high"
    print(f"ok: {len(cited)} citations link to the candidate's words at 00:05")
    assert call("GET", report_url, **{"X-API-Key": "ai-b"})[0] == 404
    print("ok: another tenant cannot read the report")
    assert call("PUT", f"{interview}/consent", {"granted": False}, **auth)[0] == 200
    wait_for("withdrawing consent removed the transcript", lambda: not call(
        "GET", report_url.replace("/report", "/summary"), **{"X-API-Key": "ai-a"})[1]["transcript"])
    assert call("DELETE", interview, **auth)[0] == 204
    assert call("GET", report_url, **{"X-API-Key": "ai-a"})[0] == 404
    print("ok: deleting the interview removed it from both services")
    logs.flush()
    text = Path(logs.name).read_text()
    for private in ("simulated-secret", "gateway-a", "hybrid retrieval", client_state):
        assert private not in text, "private data in the logs"
    print("ok: logs hold no secrets and no transcript text")


def main() -> None:
    processes: list[subprocess.Popen] = []
    with tempfile.TemporaryDirectory() as tmp:
        try:
            run(tmp, processes)
        except BaseException:
            log = Path(tmp) / "services.log"
            if log.exists():
                print(log.read_text()[-4000:])
            raise
        finally:
            for process in processes:
                process.terminate()
                process.wait(timeout=10)


if __name__ == "__main__":
    main()
