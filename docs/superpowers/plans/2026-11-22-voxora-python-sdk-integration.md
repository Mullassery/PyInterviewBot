# Voxora Python SDK + PyInterviewBot SDK Integration Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ship two independently installable Python SDKs and an opt-in Python bridge that runs PyInterviewBot interviews through Voxora voice sessions, with two small opt-in Voxora producer changes.

**Architecture:** `voxora-sdk` wraps Voxora's HTTP contracts and verifies its signed webhooks. `pyinterviewbot-sdk` wraps PyInterviewBot's ai-service HTTP API; its optional `[bridge]` extra adds `voxora_sdk` and a bridge that maps Voxora turn events to PyInterviewBot turns and PyInterviewBot answers to Voxora instructions. Voxora gains per-event webhook dispatch and a silent bridge agent so the bridge can drive content without polling or duplicate speech.

**Tech Stack:** Python >=3.11, httpx, uv_build, pytest, stdlib sqlite3/hmac/hashlib/http.server, FastAPI/Pydantic in the existing Voxora orchestrator.

**Spec:** `PyInterviewBot/docs/superpowers/specs/2026-11-22-voxora-python-sdk-integration-design.md`

## Global Constraints

- Work from `~/Desktop/Projects`. New packages are `voxora-sdk/` and `pyinterviewbot-sdk/` sibling directories with `src/` layout.
- `requires-python = ">=3.11"` for both new packages.
- Distribution/import names: `voxora-sdk`/`voxora_sdk` and `pyinterviewbot-sdk`/`pyinterviewbot_sdk`.
- No commits or branch operations; the user has not asked for them.
- No changes to PyInterviewBot's existing Rust gateway or ai-service source trees.
- Voxora changes must be opt-in: `bridge_mode` defaults to `false`; per-event dispatch is a no-op without `webhook_url`.
- Both SDKs must import and work without the other installed. Only `pyinterviewbot-sdk[bridge]` depends on `voxora-sdk`.
- Sync-only client surface in v0.1; no async methods.
- Model profile default is `default` (the profile Voxora seeds), never `interview_default`.
- Tests use fake transports; no live credentials or network calls.

## Review Focus

- Tampered, missing, or replayed signed webhook must be rejected before any PyInterviewBot turn or Voxora instruction is sent — Task 2 pins signature verification; Task 7 pins dedupe and no-side-effect replay.
- A default Voxora session (no `bridge_mode`) must still speak the mock agent's scripted lines — Task 5 pins this explicitly.
- A session with no `webhook_url` must produce no new webhook traffic — Task 4 pins this.
- Missing PyInterviewBot principal key or session token must fail closed with a clear error rather than a 403 at runtime — Task 6 pins headers and token forwarding.
- A 409 from Voxora mid-call instructions must be persisted as a visible failure, never reported as spoken — Task 7 pins it.

---

### Task 1: `voxora-sdk` core client, errors, health and decide

**Files:**
- Create: `voxora-sdk/pyproject.toml`
- Create: `voxora-sdk/src/voxora_sdk/__init__.py`
- Create: `voxora-sdk/src/voxora_sdk/errors.py`
- Create: `voxora-sdk/src/voxora_sdk/client.py`
- Create: `voxora-sdk/tests/conftest.py`
- Create: `voxora-sdk/tests/test_client.py`

**Interfaces:**
- Produces: `VoxoraConfigError(Exception)`, `VoxoraClientError(Exception)` with `.retryable: bool`.
- Produces: `VoxoraClient(base_url=None, api_key=None, timeout_seconds=None, max_retries=None, model_profile=None, client=None)`; env fallback `VOXORA_BASE_URL`, `VOXORA_API_KEY`, `VOXORA_TIMEOUT_SECONDS` (30), `VOXORA_MAX_RETRIES` (2), `VOXORA_MODEL_PROFILE` (`default`); fail closed on missing URL/key.
- Produces: `client.health.status() -> dict` calling `GET /api/v1/health`; `client.decide(system_prompt: str, user_prompt: str, model_profile: str | None = None) -> dict` calling `POST /api/v1/ai/decide` and returning the `decision` object.
- Produces: shared request behavior: `Authorization: Bearer <key>`, `X-Voxora-Application: pyinterviewbot`, retries only on `408, 429, 500, 502, 503, 504` with `Retry-After` honored, typed errors otherwise.
- Consumes: nothing.

- [ ] **Step 1: Write the failing tests**

```python
def test_missing_env_fails_closed(monkeypatch):
    monkeypatch.delenv("VOXORA_BASE_URL", raising=False)
    monkeypatch.delenv("VOXORA_API_KEY", raising=False)
    with pytest.raises(VoxoraConfigError, match="VOXORA_BASE_URL"):
        VoxoraClient()


def test_decide_sends_headers_and_returns_decision(fake_transport):
    client = VoxoraClient(base_url="https://v.test", api_key="k", client=fake_transport)
    decision = client.decide("system", "user")
    request = fake_transport.requests[-1]
    assert request["method"] == "POST"
    assert request["url"] == "https://v.test/api/v1/ai/decide"
    assert request["headers"]["X-Voxora-Application"] == "pyinterviewbot"
    assert request["json"]["model_profile"] == "default"
    assert decision == {"next_action": "probe"}


def test_retry_after_is_honored(fake_transport):
    fake_transport.queue = [fake_response(429, headers={"retry-after": "0"}), fake_response(200, {"decision": {}})]
    client = VoxoraClient(base_url="https://v.test", api_key="k", client=fake_transport)
    assert client.decide("s", "u") == {}
    assert len(fake_transport.requests) == 2


def test_non_retryable_error(fake_transport):
    fake_transport.queue = [fake_response(422)]
    client = VoxoraClient(base_url="https://v.test", api_key="k", client=fake_transport)
    with pytest.raises(VoxoraClientError) as exc:
        client.decide("s", "u")
    assert exc.value.retryable is False
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd voxora-sdk && uv run pytest -q`
Expected: FAIL (module `voxora_sdk` not importable).

- [ ] **Step 3: Implement the client**

Create `pyproject.toml` with `[build-system] requires = ["uv_build"]`, `[project] name = "voxora-sdk"`, `requires-python = ">=3.11"`, `dependencies = ["httpx>=0.27"]`, and `[tool.uv] dev-dependencies = ["pytest>=8"]`. Put reusable fake-transport fixtures in `tests/conftest.py` (a `fake_transport` object recording `method`, `url`, `json`, `headers` and returning queued responses; a `fake_response(status, json_body=None, headers=None)` factory). Implement the request helper in `client.py`; keep retry logic in one private method used by all resources.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd voxora-sdk && uv run pytest -q`
Expected: PASS (4 tests).

### Task 2: Voxora voice-session resources and signed webhook verification

**Files:**
- Create: `voxora-sdk/src/voxora_sdk/resources/__init__.py`
- Create: `voxora-sdk/src/voxora_sdk/resources/voice_sessions.py`
- Create: `voxora-sdk/src/voxora_sdk/webhooks.py`
- Create: `voxora-sdk/tests/test_voice_sessions.py`
- Create: `voxora-sdk/tests/test_webhooks.py`

**Interfaces:**
- Consumes: `VoxoraClient` request helper and errors from Task 1.
- Produces: `client.voice_sessions.create(*, external_application, external_session_id, contact: dict, agent: dict, session_metadata: dict | None = None, webhook_url: str | None = None) -> dict`; `.get(session_id) -> dict`; `.terminate(session_id) -> dict`; `.transcript(session_id) -> dict`; `.instructions.create(session_id, instruction_id, text, type_="speak") -> dict`; `.turns.submit(session_id, deltas: list[str]) -> dict`. `agent` accepts `bridge_mode` as an ordinary dict key.
- Produces: `verify_webhook(headers: Mapping[str, str], raw_body: bytes, secret: str) -> dict` and `WebhookVerificationError`; verify `x-voxora-signature` as `v1=<hex>`, HMAC-SHA256 over exact raw bytes with `hmac.compare_digest`, reject missing/invalid signatures, `event_version != "1.0"`, non-JSON bodies, and bodies over 1 MiB.

- [ ] **Step 1: Write the failing tests**

```python
def test_create_payload_matches_adr_shape(fake_transport):
    client = VoxoraClient(base_url="https://v.test", api_key="k", client=fake_transport)
    client.voice_sessions.create(
        external_application="pyinterviewbot",
        external_session_id="session_1",
        contact={"external_contact_id": "c1", "name": "Cand", "phone": "+15557001111"},
        agent={"agent_id": "a1", "model_profile": "default", "bridge_mode": True},
        session_metadata={"pib_session_id": "p1"},
        webhook_url="https://pib.test/webhooks/voxora",
    )
    body = fake_transport.requests[-1]["json"]
    assert body["external_application"] == "pyinterviewbot"
    assert body["agent"]["bridge_mode"] is True
    assert body["session_metadata"] == {"pib_session_id": "p1"}


def test_turns_and_instructions_paths(fake_transport):
    client = VoxoraClient(base_url="https://v.test", api_key="k", client=fake_transport)
    client.voice_sessions.turns.submit("s1", ["yes"])
    assert fake_transport.requests[-1]["url"].endswith("/api/v1/voice-sessions/s1/turns")
    client.voice_sessions.instructions.create("s1", "i1", "Tell me about X")
    assert fake_transport.requests[-1]["json"]["instruction_id"] == "i1"


def test_webhook_signature_verification(fake_envelope):
    import hashlib, hmac, json
    body = json.dumps(fake_envelope, sort_keys=True).encode()
    sig = "v1=" + hmac.new(b"secret", body, hashlib.sha256).hexdigest()
    assert verify_webhook({"x-voxora-signature": sig}, body, "secret") == fake_envelope
    with pytest.raises(WebhookVerificationError):
        verify_webhook({"x-voxora-signature": sig}, body + b" ", "secret")
    with pytest.raises(WebhookVerificationError):
        verify_webhook({}, body, "secret")
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd voxora-sdk && uv run pytest -q`
Expected: FAIL (`voice_sessions` and `webhooks` not implemented).

- [ ] **Step 3: Implement resources and verifier**

Add cached `voice_sessions` property to `VoxoraClient`. Implement one resource module with nested `instructions` and `turns` attributes; all methods call the Task 1 request helper. Implement the verifier with `json.loads` after signature validation and return the decoded dict.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd voxora-sdk && uv run pytest -q`
Expected: PASS (7 tests).

### Task 3: Remaining Voxora resource clients

**Files:**
- Create: `voxora-sdk/src/voxora_sdk/resources/{agents,campaigns,contacts,calls,audio,crm,audit}.py`
- Create: `voxora-sdk/tests/test_resources.py`

**Interfaces:**
- Consumes: Task 1 request helper.
- Produces on `VoxoraClient`: `.agents.list()`, `.agents.create(name, system_prompt)`; `.campaigns.list()`, `.campaigns.create(name)`, `.campaigns.import_audience(campaign_id, payload)`; `.contacts.list()`, `.contacts.create(first_name, last_name, phone)`, `.contacts.grant_consent(contact_id, source="report")`, `.contacts.is_suppressed(phone)`; `.calls.list()`, `.calls.get(call_id)`, `.calls.cancel(call_id)`; `.audio.list_assets()`, `.audio.generate_asset(payload)`, `.audio.list_batches()`; `.crm.list_connections()`, `.crm.sync(connection_id)`; `.audit.list()`. Every method returns the decoded response dict.

- [ ] **Step 1: Write a parametrized path/payload test**

```python
@pytest.mark.parametrize("call,expected_method,expected_path", [
    (lambda c: c.agents.list(), "GET", "/api/v1/agents"),
    (lambda c: c.campaigns.list(), "GET", "/api/v1/campaigns"),
    (lambda c: c.contacts.create("Cand", "A", "+15557001111"), "POST", "/api/v1/contacts"),
    (lambda c: c.calls.list(), "GET", "/api/v1/calls"),
    (lambda c: c.audio.list_assets(), "GET", "/api/v1/audio-assets"),
    (lambda c: c.crm.list_connections(), "GET", "/api/v1/integrations/crm/connections"),
    (lambda c: c.audit.list(), "GET", "/api/v1/audit"),
])
def test_resource_paths(fake_transport, call, expected_method, expected_path):
    client = VoxoraClient(base_url="https://v.test", api_key="k", client=fake_transport)
    call(client)
    request = fake_transport.requests[-1]
    assert (request["method"], request["url"]) == (expected_method, f"https://v.test{expected_path}")
```

Also assert `contacts.grant_consent` uses `PATCH /api/v1/contacts/{id}/consent` with `{"state": "granted", "source": "report"}`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd voxora-sdk && uv run pytest -q`
Expected: FAIL (attributes missing).

- [ ] **Step 3: Implement the resource modules**

Use one small class per module and a cached property on `VoxoraClient`. Do not add methods for endpoints the API does not expose (recording download, AI usage listing).

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd voxora-sdk && uv run pytest -q`
Expected: PASS (9 tests).

### Task 4: Voxora per-event webhook dispatch

**Files:**
- Modify: `Voxora-Studio/services/orchestrator/src/voxora/voice_sessions.py`
- Modify: `Voxora-Studio/services/orchestrator/src/voxora/voice_turn_loop.py`
- Modify: `Voxora-Studio/services/orchestrator/src/voxora/api.py`
- Create: `Voxora-Studio/services/orchestrator/tests/test_event_dispatch.py`

**Interfaces:**
- Produces: `record_and_dispatch_event(db, settings, tenant_id, session_id, event_type, data=None) -> dict` in `voice_sessions.py`; calls existing `db.record_voice_session_event`, then `dispatch_pending_webhooks`, catching all delivery errors.
- Consumes: existing `voice_runtime_client` fixture in `services/orchestrator/tests/test_voice_turn_loop_http.py` patterns (`HEADERS = {"Authorization": "Bearer admin-token"}`, consent seeding, `_session_payload`).

- [ ] **Step 1: Write the failing tests**

```python
def test_turn_completed_is_delivered_before_call_ends(voice_runtime_client, monkeypatch):
    delivered = []
    def fake_transport(request, timeout=None):
        delivered.append(request.data.decode())
        return FakeResponse(200)
    monkeypatch.setattr("voxora.voice_sessions.TRANSPORT", fake_transport)
    body = create_live_session(voice_runtime_client)
    voice_runtime_client.post(
        f"/api/v1/voice-sessions/{body['session_id']}/turns",
        json={"deltas": ["yes"]}, headers=HEADERS,
    )
    assert any(json.loads(payload)["event_type"] == "voice_session.turn_completed" for payload in delivered)


def test_no_webhook_url_means_no_dispatch(voice_runtime_client, monkeypatch):
    delivered = []
    monkeypatch.setattr("voxora.voice_sessions.TRANSPORT", lambda request, timeout=None: delivered.append(request) or FakeResponse(200))
    body = create_live_session(voice_runtime_client, webhook_url=None)
    voice_runtime_client.post(f"/api/v1/voice-sessions/{body['session_id']}/turns", json={"deltas": ["yes"]}, headers=HEADERS)
    assert delivered == []


def test_delivery_failure_does_not_fail_turn(voice_runtime_client, monkeypatch):
    def broken(request, timeout=None):
        raise OSError("webhook down")
    monkeypatch.setattr("voxora.voice_sessions.TRANSPORT", broken)
    body = create_live_session(voice_runtime_client)
    response = voice_runtime_client.post(f"/api/v1/voice-sessions/{body['session_id']}/turns", json={"deltas": ["yes"]}, headers=HEADERS)
    assert response.status_code == 200
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd Voxora-Studio && uv run pytest services/orchestrator/tests/test_event_dispatch.py -q`
Expected: FAIL (no mid-turn webhook delivered / helper missing).

- [ ] **Step 3: Implement dispatch**

Add the helper in `voice_sessions.py`. Replace the event-recording calls at `voice_turn_loop.py:270-284` and `api.py:1087-1092` with the helper, passing `app.state.settings` where available (`self.settings` in the engine). Leave terminal settle dispatch as-is so missed intermediate events are still delivered at settle.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd Voxora-Studio && uv run pytest services/orchestrator/tests/test_event_dispatch.py services/orchestrator/tests/test_voice_turn_loop_http.py -q`
Expected: PASS including existing `test_live_session_webhooks_dispatched_on_create_and_complete`.

### Task 5: Voxora silent bridge agent

**Files:**
- Modify: `Voxora-Studio/services/ai-runtime/src/voxora_ai/engine.py`
- Modify: `Voxora-Studio/services/orchestrator/src/voxora/models.py`
- Modify: `Voxora-Studio/services/orchestrator/src/voxora/voice_turn_loop.py`
- Modify: `Voxora-Studio/services/orchestrator/src/voxora/api.py`
- Create: `Voxora-Studio/services/orchestrator/tests/test_bridge_agent.py`

**Interfaces:**
- Produces: `SilentBridgeAgent` in `voxora_ai.engine` with `.start() -> AgentReply(text="", ended=False)`, `.respond(user_text) -> AgentReply(text="", ended=False)`, `.export_state() -> dict`, `.import_state(state)`, `.capabilities`.
- Produces: `VoiceSessionAgent.bridge_mode: bool = False`; `build_agent(llm_provider="mock", system_prompt="", bridge_mode=False)` returns `SilentBridgeAgent` when `bridge_mode=True`; raises `ValueError` if `bridge_mode=True` and `llm_provider != "mock"`.
- Consumes: Task 4 helper for event sites if the create path records events.

- [ ] **Step 1: Write the failing tests**

```python
def test_bridge_mode_speaks_only_instructions(voice_runtime_client, monkeypatch):
    delivered = []
    monkeypatch.setattr("voxora.voice_sessions.TRANSPORT", capture(delivered))
    body = create_live_session(voice_runtime_client, agent_extra={"bridge_mode": True})
    session_id = body["session_id"]
    voice_runtime_client.post(f"/api/v1/voice-sessions/{session_id}/instructions",
        json={"instruction_id": "i1", "type": "speak", "text": "Tell me about a hard bug"}, headers=HEADERS)
    turn = voice_runtime_client.post(f"/api/v1/voice-sessions/{session_id}/turns",
        json={"deltas": ["I debugged one"]}, headers=HEADERS).json()["turn"]
    assert turn["spoken_segments"] == ["Tell me about a hard bug"]


def test_default_mode_still_speaks_mock_script(voice_runtime_client):
    body = create_live_session(voice_runtime_client)
    assert body["status"] == "in_flight"
    turn = voice_runtime_client.post(f"/api/v1/voice-sessions/{body['session_id']}/turns",
        json={"deltas": ["yes"]}, headers=HEADERS).json()["turn"]
    assert turn["spoken_segments"] == [_MOCK_SCRIPT[1]]


def test_bridge_mode_with_openrouter_rejected():
    with pytest.raises(ValueError, match="bridge_mode"):
        build_agent("openrouter", "", bridge_mode=True)
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd Voxora-Studio && uv run pytest services/orchestrator/tests/test_bridge_agent.py -q`
Expected: FAIL (unknown field `bridge_mode`).

- [ ] **Step 3: Implement the agent mode**

Add `SilentBridgeAgent` to `engine.py` and export it from `voxora_ai`. Add `bridge_mode` to `VoiceSessionAgent`, persist it in `create_voice_session` session metadata, and pass `session["bridge_mode"]` into both `build_agent` call sites (`api.py:838-840` and `api.py:1142-1144`). Keep the default path unchanged.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd Voxora-Studio && uv run pytest services/orchestrator/tests/test_bridge_agent.py services/orchestrator/tests/test_voice_turn_loop_http.py services/orchestrator/tests/test_voice_sessions.py -q`
Expected: PASS (default behavior preserved).

### Task 6: `pyinterviewbot-sdk` core client

**Files:**
- Create: `pyinterviewbot-sdk/pyproject.toml`
- Create: `pyinterviewbot-sdk/src/pyinterviewbot_sdk/__init__.py`
- Create: `pyinterviewbot-sdk/src/pyinterviewbot_sdk/errors.py`
- Create: `pyinterviewbot-sdk/src/pyinterviewbot_sdk/models.py`
- Create: `pyinterviewbot-sdk/src/pyinterviewbot_sdk/client.py`
- Create: `pyinterviewbot-sdk/tests/test_client.py`

**Interfaces:**
- Produces: `SessionRef(session_id: str, session_token: str | None, question_text: str, template_id: str, workflow_id: str | None)`, `TurnResult(ai_text: str, is_complete: bool)`.
- Produces: `InterviewBotClient(base_url=None, api_key=None, principal_key=None, timeout_seconds=None, max_retries=None, client=None)` using `PYINTERVIEWBOT_BASE_URL`, `PYINTERVIEWBOT_API_KEY`, `PYINTERVIEWBOT_PRINCIPAL_KEY`; send principal key as `X-API-Key` (fall back to `X-API-Key: api_key` for legacy local setups); fail closed if neither key is present.
- Produces: `.sessions.create(template_id=None, workflow_id=None) -> SessionRef` posting `POST /sessions`; `.sessions.turn(session_id, transcript, session_token=None) -> TurnResult` posting `POST /sessions/{id}/turn` with optional `X-Session-Token`; `.sessions.summary(session_id) -> dict`; `.sessions.report(session_id) -> dict`; `.sessions.list() -> list[dict]`.
- Consumes: nothing; must not import `voxora_sdk`.

- [ ] **Step 1: Write the failing tests**

```python
def test_principal_key_and_session_token_headers(fake_transport):
    client = InterviewBotClient(base_url="https://p.test", api_key="k", principal_key="principal-1", client=fake_transport)
    session = client.sessions.create(template_id="rag_architect")
    assert fake_transport.requests[-1]["headers"]["X-API-Key"] == "principal-1"
    assert session.session_id and session.question_text
    client.sessions.turn(session.session_id, "answer", session_token=session.session_token)
    assert fake_transport.requests[-1]["headers"]["X-Session-Token"] == session.session_token


def test_missing_credentials_fail_closed(monkeypatch):
    monkeypatch.delenv("PYINTERVIEWBOT_BASE_URL", raising=False)
    monkeypatch.delenv("PYINTERVIEWBOT_API_KEY", raising=False)
    monkeypatch.delenv("PYINTERVIEWBOT_PRINCIPAL_KEY", raising=False)
    with pytest.raises(InterviewBotConfigError):
        InterviewBotClient()


def test_import_does_not_pull_voxora_sdk():
    import subprocess, sys
    result = subprocess.run([sys.executable, "-c", "import pyinterviewbot_sdk"], capture_output=True, text=True)
    assert result.returncode == 0
    assert "voxora_sdk" not in result.stdout
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd pyinterviewbot-sdk && uv run pytest -q`
Expected: FAIL (package absent).

- [ ] **Step 3: Implement the client**

`pyproject.toml` mirrors Task 1 plus an optional dependency group:
`[project.optional-dependencies] bridge = ["voxora-sdk"]`. Reuse the retry/header pattern but do not import from `voxora_sdk` — duplicate the small request helper so each package stands alone. Parse responses with dataclasses, not Pydantic, to keep dependencies minimal.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd pyinterviewbot-sdk && uv run pytest -q`
Expected: PASS (3 tests).

### Task 7: Voxora interview bridge, sqlite state and webhook receiver

**Files:**
- Create: `pyinterviewbot-sdk/src/pyinterviewbot_sdk/state.py`
- Create: `pyinterviewbot-sdk/src/pyinterviewbot_sdk/bridge.py`
- Create: `pyinterviewbot-sdk/src/pyinterviewbot_sdk/webhook_server.py`
- Create: `pyinterviewbot-sdk/tests/test_bridge.py`

**Interfaces:**
- Consumes: `VoxoraClient`, `verify_webhook`, `WebhookVerificationError` (Tasks 1-2); `InterviewBotClient`, `SessionRef`, `TurnResult` (Task 6).
- Produces: `BridgeLink(bridge_id: str, pib_session_id: str, voxora_session_id: str, session_token: str | None)`.
- Produces: `BridgeState(sqlite_path: str)` with `.save_link(link)`, `.link_for_voxora(session_id) -> BridgeLink | None`, `.mark_event(event_id)`, `.has_event(event_id) -> bool`, `.set_cursor(session_id, turn_index)`, `.cursor(session_id) -> int`, `.set_status(session_id, status)`, `.status(session_id) -> str`.
- Produces: `VoxoraInterviewBridge(voxora, bot, state, webhook_secret, agent_id, webhook_url)` with `.start_interview(*, template_id, external_session_id, contact: dict, session_metadata: dict | None = None) -> BridgeLink` and `.handle_webhook(headers, raw_body: bytes) -> dict`.
- Produces: `create_webhook_handler(bridge) -> callable` and `run_webhook_server(bridge, host="127.0.0.1", port=8080)` using stdlib `http.server`; handler returns 200 for valid/duplicate events and 401 for bad signatures.

- [ ] **Step 1: Write the failing tests**

```python
def test_happy_path_drives_turn_and_instruction(fakes):
    link = bridge.start_interview(template_id="rag_architect", external_session_id="ext1",
        contact={"external_contact_id": "c1", "name": "Cand", "phone": "+15557001111"})
    assert fakes.voxora.created["agent"]["bridge_mode"] is True
    assert fakes.voxora.created["session_metadata"]["pib_session_id"] == link.pib_session_id
    assert fakes.voxora.instructions[0][1] == start_response.question_text
    envelope = event("voice_session.turn_completed", link, event_id="e1", data={"user_text": "I debugged it", "turn_index": 1})
    result = bridge.handle_webhook(headers(envelope), body(envelope))
    assert result["status"] == "processed"
    assert fakes.bot.turns[-1][1] == "I debugged it"
    assert fakes.voxora.instructions[-1][2] == "Tell me about a hard bug"


def test_duplicate_and_tampered_events_have_no_side_effects(fakes):
    envelope = event("voice_session.turn_completed", link, event_id="e1", data={"user_text": "answer"})
    bridge.handle_webhook(headers(envelope), body(envelope))
    before = len(fakes.bot.turns)
    bridge.handle_webhook(headers(envelope), body(envelope))
    assert len(fakes.bot.turns) == before
    with pytest.raises(WebhookVerificationError):
        bridge.handle_webhook(headers(envelope), body(envelope) + b" ")


def test_turn_index_and_completion(fakes):
    bridge.handle_webhook(signed(event(... turn_index=2 ...)))  # stale event
    assert len(fakes.bot.turns) == 0
    bridge.handle_webhook(signed(event(... is_complete=True ...)))
    assert fakes.voxora.terminated == [link.voxora_session_id]


def test_instruction_409_is_recorded_not_claimed(fakes):
    fakes.voxora.instruction_error = VoxoraClientError("voxora_http_409", retryable=False)
    result = bridge.handle_webhook(signed(event(...)))
    assert result["status"] == "instruction_failed"
    assert state.status(link.voxora_session_id) == "instruction_failed"
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd pyinterviewbot-sdk && uv run pytest -q`
Expected: FAIL (bridge/state absent).

- [ ] **Step 3: Implement state, bridge and receiver**

Import `voxora_sdk` only inside `bridge.py` and `webhook_server.py` functions/classes, never at package import time. `start_interview` creates the PyInterviewBot session, saves the link, creates the Voxora session, then posts the opening `question_text` as instruction id `"opening-<bridge_id>"`. `handle_webhook` verifies first, dedupes on `event_id`, skips empty `user_text`, ignores stale `turn_index`, calls `bot.sessions.turn`, posts the returned `ai_text` as instruction id equal to the event id, terminates on `is_complete`, and records any instruction error in state. `transcript.ready` only stores metadata/status; it never feeds turns.

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd pyinterviewbot-sdk && uv run pytest -q`
Expected: PASS (7 tests total).

### Task 8: Docs, installability and full verification

**Files:**
- Create: `voxora-sdk/README.md`
- Create: `pyinterviewbot-sdk/README.md`
- Modify: `PyInterviewBot/README.md` (short SDK + bridge pointer and caveats section)
- Modify: `Voxora-Studio/README.md` (short SDK + opt-in changes pointer)

**Interfaces:**
- Consumes: all tasks.

- [ ] **Step 1: Write the package READMEs**

Each README must show `pip install -e .` and `uv add ./<dir>`, env variables from the spec, a quickstart using the exact signatures from Tasks 1-7, and an honest limitations list: no live provider verification, no recording-download or usage-list endpoint, turn diagnostics require the compiled Rust extension.

- [ ] **Step 2: Add pointers in both existing READMEs**

PyInterviewBot: note that the two SDKs are the integration path, standalone native voice remains default, and bridge mode is opt-in. Voxora: note the two opt-in producer changes and that default sessions are unchanged.

- [ ] **Step 3: Verify installability**

Run in each package: `uv build && uv run python -c "import voxora_sdk"` (or `pyinterviewbot_sdk`).
Expected: wheel/sdist build and import succeed.

- [ ] **Step 4: Verify all suites**

Run: `cd voxora-sdk && uv run pytest -q`; `cd pyinterviewbot-sdk && uv run pytest -q`; `cd Voxora-Studio && uv run pytest services/orchestrator/tests services/ai-runtime/tests -q`.
Expected: all PASS. If the full Voxora suite has pre-existing failures, record them explicitly and confirm the new/modified test files pass.

- [ ] **Step 5: Verify independence together**

Run: `cd pyinterviewbot-sdk && uv run python -c "import pyinterviewbot_sdk, sys; assert 'voxora_sdk' not in sys.modules"` and the equivalent reverse check for `voxora_sdk`.
Expected: both succeed.
