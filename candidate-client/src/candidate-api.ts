// Candidate-scoped calls to ai-service. Authenticated only by the
// per-session candidate token the gateway hands over, which can record
// consent, send integrity events and submit code — never read transcripts,
// scores or reports.

const AI_SERVICE_URL =
  (import.meta as any).env?.VITE_AI_SERVICE_URL ?? "http://127.0.0.1:8000";

export interface CandidateSession {
  sessionId: string;
  token: string;
}

export interface VisibleTest {
  name: string;
  args: unknown[];
}

export interface CodingTask {
  id: string;
  language: "python" | "sql";
  title: string;
  prompt: string;
  starter_code: string;
  time_limit_s: number;
  available: boolean;
  attempts: number;
  attempts_remaining: number;
  entrypoint?: string;
  visible_tests?: VisibleTest[];
  hidden_test_count?: number;
  schema_sql?: string;
}

export interface SubmissionResult {
  passed: number;
  total: number;
  visible_tests: { name: string; passed: boolean; error: string | null; actual: unknown }[];
  hidden_passed: number;
  hidden_total: number;
  compile_error: string | null;
  timed_out: boolean;
  stdout: string;
}

async function call(
  session: CandidateSession,
  path: string,
  init: RequestInit = {},
): Promise<Response> {
  return fetch(`${AI_SERVICE_URL}/candidate/sessions/${session.sessionId}${path}`, {
    ...init,
    headers: {
      "content-type": "application/json",
      "x-candidate-token": session.token,
      ...(init.headers ?? {}),
    },
  });
}

export async function recordConsent(session: CandidateSession, monitoring: boolean): Promise<void> {
  await call(session, "/consent", { method: "POST", body: JSON.stringify({ monitoring }) });
}

export async function sendIntegrityEvents(
  session: CandidateSession,
  events: Record<string, unknown>[],
): Promise<void> {
  if (events.length === 0) return;
  await call(session, "/integrity/events", {
    method: "POST",
    body: JSON.stringify({ events }),
    keepalive: true,
  });
}

export async function submitSelfId(
  session: CandidateSession,
  responses: Record<string, string>,
): Promise<boolean> {
  const res = await call(session, "/self-id", { method: "POST", body: JSON.stringify({ responses }) });
  return res.ok;
}

export async function identityStatus(
  session: CandidateSession,
): Promise<{ status: string; verification_url?: string | null }> {
  const res = await call(session, "/identity");
  return res.ok ? await res.json() : { status: "not_requested" };
}

export async function listCodingTasks(session: CandidateSession): Promise<CodingTask[]> {
  const res = await call(session, "/coding-tasks");
  if (!res.ok) return [];
  return (await res.json()).tasks as CodingTask[];
}

export async function submitCode(
  session: CandidateSession,
  taskId: string,
  code: string,
): Promise<SubmissionResult | string> {
  const res = await call(session, `/coding-tasks/${taskId}/submissions`, {
    method: "POST",
    body: JSON.stringify({ code }),
  });
  if (!res.ok) {
    try {
      return String((await res.json()).detail ?? `Request failed (${res.status})`);
    } catch {
      return `Request failed (${res.status})`;
    }
  }
  return (await res.json()) as SubmissionResult;
}
