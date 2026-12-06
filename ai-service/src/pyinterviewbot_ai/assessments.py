"""Coding assessments: run a submission, store it, and record rubric evidence.

Test results become evidence on the task's rubric node with
``graded_by = "code_tests"``. The mapping is deterministic, so the same code
always earns the same score. Tests measure correctness only; they say
nothing about code quality, which a reviewer judges from the stored code.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from . import db, recruiting_store, webhooks
from .code_runner import RunResult, run_submission
from .coding_tasks import CodingTask
from .models import CodingResultSummary
from .templates import InterviewTemplate

MAX_SUBMISSIONS_PER_TASK = 10
CODE_EVIDENCE_TURN = -1  # evidence from code, not from a transcript turn


class AssessmentError(Exception):
    def __init__(self, message: str, status_code: int) -> None:
        """Carry the HTTP status the API should answer with."""
        super().__init__(message)
        self.status_code = status_code


def find_task(template: InterviewTemplate, task_id: str) -> CodingTask:
    for task in template.coding_tasks:
        if task.id == task_id:
            return task
    raise AssessmentError(f"unknown coding task '{task_id}'", 404)


def score_from_result(result: RunResult) -> tuple[str, int, str]:
    """Map a test run to (status, 0-4 score, missing-information note)."""
    if result.total == 0:
        return "weak", 1, "No tests ran."
    ratio = result.passed / result.total
    failed = [t.name for t in result.tests if not t.passed and not t.hidden]
    hidden_failed = sum(1 for t in result.tests if not t.passed and t.hidden)
    missing_parts = []
    if failed:
        missing_parts.append("failed visible tests: " + ", ".join(failed))
    if hidden_failed:
        missing_parts.append(f"{hidden_failed} hidden test(s) failed")
    if result.compile_error:
        missing_parts.append("code did not run")
    if result.timed_out:
        missing_parts.append("timed out")
    missing = "; ".join(missing_parts)
    if ratio == 1.0:
        return "confirmed", 4, ""
    if ratio >= 0.75:
        return "confirmed", 3, missing
    if ratio >= 0.5:
        return "weak", 2, missing
    return "weak", 1, missing


def _public_tests(result: RunResult) -> list[dict[str, Any]]:
    return [
        {
            "name": test.name,
            "passed": test.passed,
            "error": test.error,
            "actual": test.actual,
        }
        for test in result.tests
        if not test.hidden
    ]


@dataclass(frozen=True)
class SubmissionOutcome:
    submission_id: int
    result: RunResult
    status: str
    score: int

    def candidate_view(self) -> dict[str, Any]:
        hidden = [t for t in self.result.tests if t.hidden]
        return {
            "submission_id": self.submission_id,
            "language": self.result.language,
            "passed": self.result.passed,
            "total": self.result.total,
            "visible_tests": _public_tests(self.result),
            "hidden_passed": sum(1 for t in hidden if t.passed),
            "hidden_total": len(hidden),
            "compile_error": self.result.compile_error,
            "timed_out": self.result.timed_out,
            "stdout": self.result.stdout,
            "duration_ms": self.result.duration_ms,
        }


async def submit(
    session_id: UUID,
    row: Any,
    template: InterviewTemplate,
    task_id: str,
    code: str,
) -> SubmissionOutcome:
    task = find_task(template, task_id)
    previous = await recruiting_store.list_submissions(session_id, task_id)
    if len(previous) >= MAX_SUBMISSIONS_PER_TASK:
        raise AssessmentError(
            f"submission limit of {MAX_SUBMISSIONS_PER_TASK} reached for this task", 429
        )
    result = await run_submission(task, code)
    status, score, missing = score_from_result(result)
    hidden = [t for t in result.tests if t.hidden]
    submission_id = await recruiting_store.record_submission(
        session_id,
        {
            "task_id": task.id,
            "node": task.node,
            "language": task.language,
            "code": code,
            "passed": result.passed,
            "total": result.total,
            "hidden_passed": sum(1 for t in hidden if t.passed),
            "hidden_total": len(hidden),
            "compile_error": result.compile_error,
            "timed_out": result.timed_out,
            "backend": result.backend,
            "duration_ms": result.duration_ms,
            "results": [
                {
                    "name": t.name,
                    "hidden": t.hidden,
                    "passed": t.passed,
                    "error": t.error,
                }
                for t in result.tests
            ],
        },
    )
    await db.record_evidence(
        session_id,
        task.node,
        status,
        f"Coding task '{task.title}': {result.passed}/{result.total} tests passed"
        + (f" ({result.language}, {result.backend})" if result.total else ""),
        CODE_EVIDENCE_TURN,
        competency=template.competency,
        score=score,
        confidence="high",
        missing=missing,
        graded_by="code_tests",
        grader_model=f"tests:{task.id}",
    )
    await webhooks.emit_safely(
        row["owner_subject"],
        "assessment.submitted",
        webhooks.session_payload(
            row,
            task_id=task.id,
            passed=result.passed,
            total=result.total,
        ),
    )
    return SubmissionOutcome(submission_id, result, status, score)


async def summaries(session_id: UUID, template: InterviewTemplate) -> list[CodingResultSummary]:
    rows = await recruiting_store.list_submissions(session_id)
    out: list[CodingResultSummary] = []
    for task in template.coding_tasks:
        attempts = [r for r in rows if r.task_id == task.id]
        latest = attempts[-1] if attempts else None
        out.append(
            CodingResultSummary(
                task_id=task.id,
                title=task.title,
                node=task.node,
                language=task.language,
                attempts=len(attempts),
                passed=latest.passed if latest else 0,
                total=latest.total if latest else 0,
                hidden_passed=latest.hidden_passed if latest else 0,
                hidden_total=latest.hidden_total if latest else 0,
                compile_error=latest.compile_error if latest else None,
                timed_out=latest.timed_out if latest else False,
                backend=latest.backend if latest else None,
                last_submitted_at=latest.created_at if latest else None,
            )
        )
    return out


__all__ = [
    "CODE_EVIDENCE_TURN",
    "MAX_SUBMISSIONS_PER_TASK",
    "AssessmentError",
    "SubmissionOutcome",
    "find_task",
    "score_from_result",
    "submit",
    "summaries",
]
