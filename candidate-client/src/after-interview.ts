// Shown after the interview: an identity-check link if the recruiter asked
// for one, and an optional, voluntary self-identification form used only for
// aggregate fairness monitoring.

import { identityStatus, submitSelfId, type CandidateSession } from "./candidate-api";

const FIELDS: { key: string; label: string; options: [string, string][] }[] = [
  {
    key: "gender",
    label: "Gender",
    options: [
      ["woman", "Woman"],
      ["man", "Man"],
      ["non-binary", "Non-binary"],
      ["self-described", "Self-described"],
    ],
  },
  {
    key: "age_band",
    label: "Age",
    options: [
      ["under-25", "Under 25"],
      ["25-39", "25–39"],
      ["40-54", "40–54"],
      ["55-plus", "55 or over"],
    ],
  },
  {
    key: "disability",
    label: "Do you consider yourself to have a disability?",
    options: [
      ["yes", "Yes"],
      ["no", "No"],
    ],
  },
];

export async function renderAfterInterview(root: HTMLElement, session: CandidateSession): Promise<void> {
  try {
    const identity = await identityStatus(session);
    if (identity.status === "pending" && identity.verification_url) {
      const card = document.createElement("div");
      card.className = "card";
      const link = document.createElement("a");
      link.href = identity.verification_url;
      link.target = "_blank";
      link.rel = "noopener";
      link.textContent = "Verify your identity";
      card.innerHTML = `<h1>Identity check</h1><p class="hint">The hiring team asked for an identity
        check. It is run by a specialist provider; your documents are not shared with the interviewer.</p>`;
      card.appendChild(link);
      root.appendChild(card);
    }
  } catch {
    // Optional step; never block the end of the interview.
  }
  root.appendChild(selfIdForm(session));
}

function selfIdForm(session: CandidateSession): HTMLElement {
  const card = document.createElement("form");
  card.className = "card";
  const selects = FIELDS.map(
    (f) => `<label>${f.label}
      <select name="${f.key}">
        <option value="">— skip —</option>
        ${f.options.map(([value, text]) => `<option value="${value}">${text}</option>`).join("")}
        <option value="prefer_not_to_say">Prefer not to say</option>
      </select></label>`,
  ).join("");
  card.innerHTML = `<h1>Optional: help us check our process is fair</h1>
    <p class="hint">Completely voluntary. Your answers are stored separately, are never shown to the
    interviewer, the scoring system or the person reviewing your interview, and are only used in
    anonymised totals to check that candidates are treated equally.</p>
    ${selects}
    <button type="submit" class="secondary">Submit</button> <span class="hint" aria-live="polite"></span>`;
  const status = card.querySelector("span.hint:last-of-type") as HTMLSpanElement;
  card.addEventListener("submit", async (event) => {
    event.preventDefault();
    const responses: Record<string, string> = {};
    for (const select of card.querySelectorAll("select")) {
      if (select.value) responses[select.name] = select.value;
    }
    if (Object.keys(responses).length === 0) {
      status.textContent = "Nothing selected; nothing was sent.";
      return;
    }
    const ok = await submitSelfId(session, responses);
    status.textContent = ok ? "Thank you." : "Could not send; you can skip this.";
    if (ok) (card.querySelector("button") as HTMLButtonElement).disabled = true;
  });
  return card;
}
