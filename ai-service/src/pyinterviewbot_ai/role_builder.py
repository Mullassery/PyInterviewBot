"""Resume screening and job-description-to-template drafts.

Both are deterministic and offline (keyword taxonomy in ``documents.py``), so
they cannot invent skills or claims. Their output is decision support:

- Screening shows which job competencies a resume mentions and the sentence
  that mentions each. A missing keyword is not evidence the candidate lacks
  the skill; the interview exists to verify. There is no fit score and no
  reject recommendation.
- A JD draft is a self-contained template snapshot. It only becomes usable
  through the workflow lifecycle (version, sandbox test, human approval,
  deploy), like any other template change.
"""

from __future__ import annotations

import hashlib
from typing import Any

from .coding_tasks import BACKEND_RETRY_TASK, DATA_QUALITY_SQL_TASK, CodingTask
from .documents import SKILL_TAXONOMY, detect_skills, extract_resume_claims
from .providers.base import EvidenceNodeSpec
from .templates import InterviewTemplate, _generic_prompt
from .workflow_models import TemplateSnapshot, snapshot_from_template

MAX_COMPETENCIES = 4
TEMPLATE_FOR_COMPETENCY = {
    "rag_architecture": "rag_architect",
    "distributed_systems": "backend_engineer",
    "data_engineering": "data_engineer",
}
TASKS_FOR_COMPETENCY: dict[str, CodingTask] = {
    "distributed_systems": BACKEND_RETRY_TASK,
    "data_engineering": DATA_QUALITY_SQL_TASK,
}
SCREENING_NOTE = (
    "Keyword-based screening. A competency missing from the resume is not evidence the "
    "candidate lacks it; use the interview to verify. No fit score or rejection is produced."
)


class RoleBuilderError(ValueError):
    pass


def screen_resume(job_description: str, resume_text: str) -> dict[str, Any]:
    jd_skills = [s for s in detect_skills(job_description) if s in SKILL_TAXONOMY]
    resume_skills = [s for s in detect_skills(resume_text) if s in SKILL_TAXONOMY]
    matched = []
    for skill in jd_skills:
        if skill not in resume_skills:
            continue
        sentences = extract_resume_claims(resume_text, [skill])
        matched.append(
            {
                "competency": skill,
                "description": SKILL_TAXONOMY[skill][0],
                "resume_evidence": sentences[0] if sentences else "",
                "verify_with": list(SKILL_TAXONOMY[skill][1]),
            }
        )
    not_found = [
        {"competency": s, "description": SKILL_TAXONOMY[s][0]}
        for s in jd_skills
        if s not in resume_skills
    ]
    suggested = next(
        (TEMPLATE_FOR_COMPETENCY[m["competency"]] for m in matched
         if m["competency"] in TEMPLATE_FOR_COMPETENCY),
        next((TEMPLATE_FOR_COMPETENCY[s] for s in jd_skills if s in TEMPLATE_FOR_COMPETENCY), None),
    )
    return {
        "jd_competencies": jd_skills,
        "resume_competencies": resume_skills,
        "matched": matched,
        "not_found_in_resume": not_found,
        "additional_resume_competencies": [s for s in resume_skills if s not in jd_skills],
        "jd_coverage": round(len(matched) / len(jd_skills), 3) if jd_skills else None,
        "suggested_template_id": suggested,
        "claims_to_probe": [m["resume_evidence"] for m in matched if m["resume_evidence"]],
        "decision_support_only": True,
        "note": SCREENING_NOTE,
    }


def _question(prompt: str) -> str:
    phrase = prompt[0].lower() + prompt[1:]
    return f"Walk me through a real example of {phrase.rstrip('.')}, and what you personally did."


def template_from_jd(
    job_description: str, *, title: str | None = None, role: str | None = None
) -> TemplateSnapshot:
    skills = [s for s in detect_skills(job_description) if s in SKILL_TAXONOMY]
    skills = skills[:MAX_COMPETENCIES]
    if not skills:
        raise RoleBuilderError(
            "no recognised competencies in this job description; extend the skill "
            "taxonomy or start from a built-in template"
        )
    digest = hashlib.sha256(job_description.strip().encode()).hexdigest()[:10]
    nodes = tuple(
        EvidenceNodeSpec(
            skill,
            f"{SKILL_TAXONOMY[skill][0]}: " + "; ".join(SKILL_TAXONOMY[skill][1]),
        )
        for skill in skills
    )
    bank: list[str] = []
    for skill in skills:
        description, prompts = SKILL_TAXONOMY[skill]
        bank.append(
            f"Tell me about recent work involving {description.lower()}, "
            "and the part you personally owned."
        )
        bank.extend(_question(prompt) for prompt in prompts[:2])
    tasks = tuple(
        TASKS_FOR_COMPETENCY[skill].model_copy(update={"node": skill})
        for skill in skills
        if skill in TASKS_FOR_COMPETENCY
    )
    role_name = (role or "").strip() or "Role from job description"
    template = InterviewTemplate(
        id=f"jd_{digest}",
        title=(title or "").strip() or f"{role_name} — generated from job description",
        role=role_name,
        competency=skills[0],
        description=", ".join(SKILL_TAXONOMY[s][0].lower() for s in skills),
        nodes=nodes,
        question_bank=tuple(bank),
        max_turns=min(10, 2 + 2 * len(skills)),
        evaluation_notes=(
            "Generated deterministically from a job description; review every node and "
            "question before approval."
        ),
        coding_tasks=tasks,
    )
    template = InterviewTemplate(**{**template.__dict__, "system_prompt": _generic_prompt(template)})
    return snapshot_from_template(template)


__all__ = ["RoleBuilderError", "screen_resume", "template_from_jd"]
