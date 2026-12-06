// Coding exercise panel. Candidates see the prompt, starter code and their
// visible test results; hidden tests report only how many passed.

import {
  listCodingTasks,
  submitCode,
  type CandidateSession,
  type CodingTask,
  type SubmissionResult,
} from "./candidate-api";

function escapeHtml(value: string): string {
  const div = document.createElement("div");
  div.textContent = value;
  return div.innerHTML;
}

export async function renderCodingTasks(root: HTMLElement, session: CandidateSession): Promise<void> {
  const tasks = await listCodingTasks(session);
  if (tasks.length === 0) return;
  const section = document.createElement("div");
  section.className = "card coding";
  section.innerHTML = `<h1>Coding exercise</h1>
    <p class="hint">Run your solution as often as you need (up to the attempt limit). Your latest
    attempt is what the reviewer sees.</p>`;
  root.appendChild(section);
  for (const task of tasks) section.appendChild(renderTask(task, session));
}

function renderTask(task: CodingTask, session: CandidateSession): HTMLElement {
  const wrapper = document.createElement("div");
  wrapper.className = "coding-task";
  const tests = (task.visible_tests ?? [])
    .map((t) => `<li><code>${escapeHtml(t.name)}</code>: ${escapeHtml(JSON.stringify(t.args))}</li>`)
    .join("");
  wrapper.innerHTML = `
    <h2>${escapeHtml(task.title)} <span class="hint">(${task.language})</span></h2>
    <p>${escapeHtml(task.prompt)}</p>
    ${task.schema_sql ? `<details><summary>Schema and data</summary><pre>${escapeHtml(task.schema_sql)}</pre></details>` : ""}
    ${tests ? `<p class="hint">Example inputs:</p><ul class="hint">${tests}</ul>` : ""}
    ${task.hidden_test_count ? `<p class="hint">Plus ${task.hidden_test_count} hidden test(s).</p>` : ""}
    <textarea data-integrity="code" spellcheck="false" rows="12" aria-label="Your solution"></textarea>
    <button class="run">Run tests</button>
    <span class="hint attempts"></span>
    <div class="result" aria-live="polite"></div>`;
  const editor = wrapper.querySelector("textarea") as HTMLTextAreaElement;
  const button = wrapper.querySelector("button.run") as HTMLButtonElement;
  const attempts = wrapper.querySelector(".attempts") as HTMLSpanElement;
  const result = wrapper.querySelector(".result") as HTMLDivElement;
  editor.value = task.starter_code;
  let remaining = task.attempts_remaining;
  const refresh = () => {
    attempts.textContent = ` ${remaining} attempt(s) left`;
    button.disabled = !task.available || remaining <= 0;
  };
  if (!task.available) result.textContent = "This exercise is not available on this deployment.";
  refresh();
  editor.addEventListener("keydown", (event) => {
    if (event.key === "Tab") {
      event.preventDefault();
      const start = editor.selectionStart;
      editor.setRangeText("    ", start, editor.selectionEnd, "end");
    }
  });
  button.addEventListener("click", async () => {
    button.disabled = true;
    result.textContent = "Running…";
    const outcome = await submitCode(session, task.id, editor.value);
    if (typeof outcome === "string") {
      result.textContent = outcome;
    } else {
      remaining -= 1;
      result.innerHTML = renderResult(outcome);
    }
    refresh();
  });
  return wrapper;
}

function renderResult(r: SubmissionResult): string {
  if (r.compile_error) return `<p class="fail">Could not run: <code>${escapeHtml(r.compile_error)}</code></p>`;
  if (r.timed_out) return `<p class="fail">Timed out.</p>`;
  const rows = r.visible_tests
    .map(
      (t) =>
        `<li class="${t.passed ? "pass" : "fail"}">${t.passed ? "✓" : "✗"} ${escapeHtml(t.name)}` +
        (t.passed ? "" : ` — got <code>${escapeHtml(JSON.stringify(t.actual ?? t.error))}</code>`) +
        `</li>`,
    )
    .join("");
  const hidden = r.hidden_total ? `<p class="hint">Hidden tests: ${r.hidden_passed}/${r.hidden_total} passed.</p>` : "";
  return `<p><strong>${r.passed}/${r.total} passed</strong></p><ul>${rows}</ul>${hidden}`;
}
