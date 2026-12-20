// Recruiter/hiring-manager view (spec §24). Talks to ai-service directly —
// this is the one surface where transcript + evidence are allowed to
// appear (see docs/ARCHITECTURE.md for why that boundary is drawn here
// rather than through the candidate-facing gateway).

const AI_SERVICE_URL = (import.meta as any).env?.VITE_AI_SERVICE_URL ?? "http://127.0.0.1:8000";
const API_KEY_STORAGE = "pyinterviewbot.apiKey";

async function apiFetch(path: string, init: RequestInit = {}): Promise<Response> {
  const withKey = (key: string | null): RequestInit => ({
    ...init,
    headers: {
      ...(init.body ? { "content-type": "application/json" } : {}),
      ...(key ? { "X-API-Key": key } : {}),
    },
  });
  let key = sessionStorage.getItem(API_KEY_STORAGE);
  const response = await fetch(`${AI_SERVICE_URL}${path}`, withKey(key));
  if (response.status !== 401 && response.status !== 403) return response;

  sessionStorage.removeItem(API_KEY_STORAGE);
  key = window.prompt("AI service tenant API key")?.trim() || "";
  if (!key) return response;
  sessionStorage.setItem(API_KEY_STORAGE, key);
  return fetch(`${AI_SERVICE_URL}${path}`, withKey(key));
}

interface NodeAssessment {
  node: string;
  description: string;
  status: string;
  score: number | null;
  confidence: string | null;
  missing_information: string[];
  priority: string;
  citations: { transcript_turn: number; quote: string; quote_verified: boolean | null; graded_by: string | null }[];
}

interface Report {
  node_assessments: NodeAssessment[];
  red_flags: { code: string; severity: string; message: string; source: string }[];
  coding_results: {
    title: string;
    language: string;
    attempts: number;
    passed: number;
    total: number;
    hidden_passed: number;
    hidden_total: number;
  }[];
  integrity: {
    monitoring_consented: boolean | null;
    identity_status: string;
    risk_level: string;
    signals: { code: string; severity: string; message: string }[];
    note: string;
  } | null;
  overall_uncertainty: string;
  evidence_coverage: number;
  citation_check?: { verified_spans: number; quotes_not_in_answer: number; whole_answer_only: number };
}

interface StageInfo {
  stage: string;
  allowed_next: string[];
}

interface SessionListItem {
  session_id: string;
  created_at: string;
  resume_claim: string;
  is_complete: boolean;
  turn_count: number;
}

interface TranscriptSegment {
  turn_number: number;
  speaker: "ai" | "candidate" | "interviewer" | "unknown";
  text: string;
}

const SPEAKER_LABELS: Record<TranscriptSegment["speaker"], string> = {
  ai: "Interviewer",
  interviewer: "Interviewer",
  candidate: "Candidate",
  unknown: "Unidentified speaker",
};

interface EvidenceRecord {
  competency: string;
  node: string;
  status: string;
  note: string;
  turn_number: number;
}

interface SessionSummary {
  session_id: string;
  resume_claim: string;
  is_complete: boolean;
  transcript: TranscriptSegment[];
  evidence: EvidenceRecord[];
}

export async function renderRecruiterView(root: HTMLElement): Promise<void> {
  root.innerHTML = `<div class="card" style="max-width:640px;text-align:left"><h1>Recruiter view</h1><div id="rv-body">Loading sessions…</div></div>`;
  const body = document.getElementById("rv-body")!;

  const params = new URLSearchParams(location.search);
  const preselect = params.get("session");

  let sessions: SessionListItem[] = [];
  try {
    const res = await apiFetch("/sessions");
    if (!res.ok) {
      body.textContent = "Could not load sessions. Check your tenant API key.";
      return;
    }
    sessions = await res.json();
  } catch {
    body.textContent = "Could not reach ai-service. Is it running on " + AI_SERVICE_URL + "?";
    return;
  }

  if (sessions.length === 0) {
    body.textContent = "No interview sessions yet.";
    return;
  }

  const options = sessions
    .map(
      (s) =>
        `<option value="${s.session_id}" ${s.session_id === preselect ? "selected" : ""}>` +
        `${s.created_at.slice(0, 19)} — ${s.is_complete ? "complete" : "in progress"} (${s.turn_count} turns)` +
        `</option>`,
    )
    .join("");

  body.innerHTML = `
    <select id="rv-select" style="width:100%;padding:8px;margin-bottom:16px">${options}</select>
    <div id="rv-detail"></div>
  `;

  const select = document.getElementById("rv-select") as HTMLSelectElement;
  select.addEventListener("change", () => loadSummary(select.value));
  await loadSummary(select.value || sessions[0].session_id);
}

async function loadSummary(sessionId: string): Promise<void> {
  const detail = document.getElementById("rv-detail")!;
  detail.textContent = "Loading…";

  const res = await apiFetch(`/sessions/${sessionId}/summary`);
  if (!res.ok) {
    detail.textContent = "Could not load that session.";
    return;
  }
  const summary: SessionSummary = await res.json();
  const [reportRes, stageRes] = await Promise.all([
    apiFetch(`/sessions/${sessionId}/report`),
    apiFetch(`/sessions/${sessionId}/stage`),
  ]);
  const report: Report | null = reportRes.ok ? await reportRes.json() : null;
  const stage: StageInfo | null = stageRes.ok ? await stageRes.json() : null;

  const evidenceRows = summary.evidence
    .map(
      (e) =>
        `<tr><td>${escapeHtml(e.node)}</td><td>${statusBadge(e.status)}</td><td>${escapeHtml(e.note)}</td><td>${e.turn_number < 0 ? "coding test" : `turn ${e.turn_number}`}</td></tr>`,
    )
    .join("");

  const transcriptRows = summary.transcript
    .map(
      (t) =>
        `<p><strong>${SPEAKER_LABELS[t.speaker] ?? "Unidentified speaker"}:</strong> ${escapeHtml(t.text)}</p>`,
    )
    .join("");

  detail.innerHTML = `
    <p class="hint"><strong>Resume claim:</strong> ${escapeHtml(summary.resume_claim || "(none)")}</p>
    <p class="hint"><strong>Status:</strong> ${summary.is_complete ? "Complete" : "In progress"}</p>
    ${stage ? renderStage(stage) : ""}
    ${report ? renderReport(report) : ""}

    <h2 style="font-size:1rem;margin-top:24px">Evidence log</h2>
    <table style="width:100%;border-collapse:collapse;font-size:0.9rem">
      <thead><tr><th align="left">Node</th><th align="left">Status</th><th align="left">Note</th><th align="left">Turn</th></tr></thead>
      <tbody>${evidenceRows || '<tr><td colspan="4">No evidence recorded yet.</td></tr>'}</tbody>
    </table>

    <h2 style="font-size:1rem;margin-top:24px">Transcript</h2>
    <div style="font-size:0.9rem;line-height:1.6">${transcriptRows}</div>
  `;

  const stageSelect = document.getElementById("rv-stage") as HTMLSelectElement | null;
  const stageButton = document.getElementById("rv-stage-btn") as HTMLButtonElement | null;
  stageButton?.addEventListener("click", async () => {
    if (!stageSelect?.value) return;
    const note = (document.getElementById("rv-stage-note") as HTMLInputElement | null)?.value ?? "";
    const result = await apiFetch(`/sessions/${sessionId}/stage`, {
      method: "PUT",
      body: JSON.stringify({ stage: stageSelect.value, note }),
    });
    if (!result.ok) window.alert((await result.json()).detail ?? "Could not change stage.");
    await loadSummary(sessionId);
  });

  const idvButton = document.getElementById("rv-idv-btn") as HTMLButtonElement | null;
  const idvResult = document.getElementById("rv-idv-result");
  idvButton?.addEventListener("click", async () => {
    idvButton.disabled = true;
    const response = await apiFetch(`/sessions/${sessionId}/identity/verification`, { method: "POST" });
    const body = await response.json();
    if (idvResult) {
      idvResult.innerHTML = response.ok
        ? `Send the candidate this link: <a href="${escapeHtml(body.verification_url)}" target="_blank" rel="noopener">${escapeHtml(body.verification_url)}</a>`
        : escapeHtml(String(body.detail ?? "Could not start verification."));
    }
    idvButton.disabled = false;
  });
}

function renderStage(stage: StageInfo): string {
  const options = stage.allowed_next
    .map((s) => `<option value="${escapeHtml(s)}">${escapeHtml(s)}</option>`)
    .join("");
  return `<p class="hint"><strong>Pipeline stage:</strong> ${escapeHtml(stage.stage)}
    ${options ? `<select id="rv-stage"><option value="">Move to…</option>${options}</select>
    <input id="rv-stage-note" type="text" maxlength="500" placeholder="Reason (optional)" aria-label="Reason for stage change" />
    <button id="rv-stage-btn" class="secondary" style="padding:4px 10px">Apply</button>` : ""}
    <br/>Hiring decisions are made here by a person; the system never rejects or advances a candidate.</p>`;
}

function renderReport(report: Report): string {
  const nodes = report.node_assessments
    .map(
      (n) =>
        `<tr><td>${escapeHtml(n.node)}</td><td>${statusBadge(n.status)}</td>` +
        `<td>${n.score === null ? "—" : `${n.score}/4`}</td><td>${escapeHtml(n.confidence ?? "—")}</td>` +
        `<td>${escapeHtml(n.missing_information.join("; ") || "—")}</td></tr>`,
    )
    .join("");
  const coding = report.coding_results
    .map(
      (c) =>
        `<li>${escapeHtml(c.title)} (${escapeHtml(c.language)}): ` +
        (c.attempts
          ? `${c.passed}/${c.total} tests (hidden ${c.hidden_passed}/${c.hidden_total}), ${c.attempts} attempt(s)`
          : "not attempted") +
        `</li>`,
    )
    .join("");
  const cited = report.node_assessments
    .flatMap((n) => n.citations.filter((c) => c.graded_by !== "code_tests").slice(-1).map((c) => ({ node: n.node, c })))
    .map(
      ({ node, c }) =>
        `<li><strong>${escapeHtml(node)}</strong> (turn ${c.transcript_turn}): “${escapeHtml(c.quote)}” ` +
        (c.quote_verified === true
          ? `<span title="Exact words checked against the answer" style="color:#4caf50">✓ exact words</span>`
          : c.quote_verified === false
            ? `<span style="color:#e53935">grader cited words not in the answer — whole answer shown</span>`
            : `<span class="hint">whole answer</span>`) +
        `</li>`,
    )
    .join("");
  const check = report.citation_check;
  const integrity = report.integrity;
  const signals = (integrity?.signals ?? [])
    .map((s) => `<li><strong>${escapeHtml(s.severity)}</strong>: ${escapeHtml(s.message)}</li>`)
    .join("");
  return `
    <h2 style="font-size:1rem;margin-top:24px">Competency scores</h2>
    <p class="hint">Coverage ${(report.evidence_coverage * 100).toFixed(0)}% · uncertainty ${escapeHtml(report.overall_uncertainty)}</p>
    <table style="width:100%;border-collapse:collapse;font-size:0.9rem">
      <thead><tr><th align="left">Node</th><th align="left">Status</th><th align="left">Score</th><th align="left">Confidence</th><th align="left">Missing</th></tr></thead>
      <tbody>${nodes}</tbody>
    </table>
    ${cited ? `<h2 style="font-size:1rem;margin-top:24px">Cited evidence</h2>
      ${check ? `<p class="hint">${check.verified_spans} exact quote(s) checked against the answer · ${check.quotes_not_in_answer} not found in the answer</p>` : ""}
      <ul style="font-size:0.9rem">${cited}</ul>` : ""}
    ${coding ? `<h2 style="font-size:1rem;margin-top:24px">Coding</h2><ul class="hint">${coding}</ul>` : ""}
    ${
      integrity
        ? `<h2 style="font-size:1rem;margin-top:24px">Integrity — ${escapeHtml(integrity.risk_level)}</h2>
           <p class="hint">Monitoring consent: ${integrity.monitoring_consented === null ? "not asked" : integrity.monitoring_consented ? "given" : "declined"} ·
           identity: ${escapeHtml(integrity.identity_status)}. ${escapeHtml(integrity.note)}</p>
           <p class="hint"><button id="rv-idv-btn" class="secondary" style="padding:4px 10px">Request ID verification</button>
           <span id="rv-idv-result"></span></p>
           ${signals ? `<ul class="hint">${signals}</ul>` : ""}`
        : ""
    }`;
}

function statusBadge(status: string): string {
  const colors: Record<string, string> = {
    confirmed: "#4caf50",
    weak: "#ffb300",
    contradicted: "#e53935",
    not_addressed: "#8b93a1",
  };
  const color = colors[status] ?? "#8b93a1";
  return `<span style="color:${color};font-weight:600">${escapeHtml(status)}</span>`;
}

function escapeHtml(s: string): string {
  const div = document.createElement("div");
  div.textContent = s;
  return div.innerHTML;
}
