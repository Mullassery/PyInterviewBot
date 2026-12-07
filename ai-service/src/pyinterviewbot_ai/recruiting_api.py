"""HTTP routes for assessments, integrity, pipeline, webhooks and role tools.

Two kinds of caller:

- Candidate routes (``/candidate/sessions/{id}/...``) authenticate with the
  per-session ``X-Candidate-Token`` returned when the session starts. That
  token can record consent, send integrity events, list coding tasks and
  submit code for its own session, and nothing else: it cannot take interview
  turns or read transcripts, evidence or reports.
- Recruiter routes use the tenant API key like the rest of the service.
"""

from __future__ import annotations

import hmac
import os
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request

from . import (
    assessments,
    ats_connectors,
    db,
    fairness,
    identity_providers,
    integrity,
    pipeline,
    recruiting_store,
    role_builder,
    webhooks,
    workflow_routing,
    workflow_store,
)
from .auth import Principal, hash_session_token, require_tenant_auth
from .authz import authorized_session
from .code_runner import RunnerUnavailableError, language_available
from .models import (
    AtsLinkRequest,
    CodeSubmissionRequest,
    ConsentRequest,
    IdentityCheckRequest,
    IntegrityEventBatch,
    JdTemplateRequest,
    ResumeScreenRequest,
    SelfIdRequest,
    StageUpdateRequest,
    WebhookCreateRequest,
)
from .workflow_models import WorkflowDraft

router = APIRouter()
PrincipalDep = Annotated[Principal, Depends(require_tenant_auth)]


async def candidate_session(
    session_id: UUID, x_candidate_token: str | None = Header(default=None)
) -> Any:
    row = await db.get_session_row(session_id)
    stored = (row["candidate_token_hash"] or "") if row is not None else ""
    if (
        row is None
        or not stored
        or not x_candidate_token
        or not hmac.compare_digest(hash_session_token(x_candidate_token), stored)
    ):
        # Same answer for unknown sessions and bad tokens: no enumeration.
        raise HTTPException(status_code=403, detail="invalid candidate token")
    return row


CandidateRow = Annotated[Any, Depends(candidate_session)]


async def _audit(principal: Principal, row: Any, action: str, details: dict[str, Any]) -> None:
    await db.record_ai_audit(
        action=action,
        actor_subject=principal.subject,
        tenant_subject=row["owner_subject"],
        target_type="session",
        target_id=str(row["id"]),
        details=details,
    )


# --------------------------------------------------------------- candidate


def _client_address(request: Request) -> str:
    if os.environ.get("PYINTERVIEWBOT_TRUST_FORWARDED_FOR", "").strip() in {
        "1",
        "true",
        "yes",
    }:
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            return forwarded.split(",", 1)[0].strip()
    return request.client.host if request.client else "unknown"


@router.post("/candidate/sessions/{session_id}/consent")
async def candidate_consent(
    session_id: UUID, req: ConsentRequest, row: CandidateRow, request: Request
) -> dict:
    await recruiting_store.set_consent(session_id, req.monitoring)
    if req.monitoring:
        await integrity.record_device(
            session_id,
            row["owner_subject"],
            _client_address(request),
            request.headers.get("user-agent", ""),
        )
    return {"session_id": str(session_id), "monitoring": req.monitoring}


@router.post("/candidate/sessions/{session_id}/self-id")
async def candidate_self_id(
    session_id: UUID, req: SelfIdRequest, row: CandidateRow
) -> dict:
    try:
        await fairness.record_self_id(session_id, req.responses)
    except fairness.FairnessError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"recorded": True}


@router.get("/candidate/sessions/{session_id}/identity")
async def candidate_identity(session_id: UUID, row: CandidateRow) -> dict:
    latest = await identity_providers.latest_request(session_id)
    if latest is None:
        return {"status": "not_requested"}
    return {
        "status": latest["status"],
        "verification_url": latest["verification_url"]
        if latest["status"] == "pending"
        else None,
    }


@router.post("/candidate/sessions/{session_id}/integrity/events")
async def candidate_integrity_events(
    session_id: UUID, req: IntegrityEventBatch, row: CandidateRow
) -> dict:
    try:
        accepted = await integrity.record_events(session_id, req.events)
    except integrity.IntegrityError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return {"accepted": accepted}


@router.get("/candidate/sessions/{session_id}/coding-tasks")
async def candidate_coding_tasks(session_id: UUID, row: CandidateRow) -> dict:
    template = workflow_routing.session_template(row)
    submissions = await recruiting_store.list_submissions(session_id)
    tasks = []
    for task in template.coding_tasks:
        attempts = [s for s in submissions if s.task_id == task.id]
        tasks.append(
            {
                **task.candidate_view(),
                "available": language_available(task.language),
                "attempts": len(attempts),
                "attempts_remaining": max(
                    0, assessments.MAX_SUBMISSIONS_PER_TASK - len(attempts)
                ),
            }
        )
    return {"session_id": str(session_id), "tasks": tasks}


@router.post("/candidate/sessions/{session_id}/coding-tasks/{task_id}/submissions")
async def candidate_submit_code(
    session_id: UUID, task_id: str, req: CodeSubmissionRequest, row: CandidateRow
) -> dict:
    template = workflow_routing.session_template(row)
    try:
        outcome = await assessments.submit(session_id, row, template, task_id, req.code)
    except assessments.AssessmentError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except RunnerUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return outcome.candidate_view()


# --------------------------------------------------------------- recruiter


@router.get("/sessions/{session_id}/coding")
async def recruiter_coding(session_id: UUID, principal: PrincipalDep) -> dict:
    row = await authorized_session(session_id, principal)
    template = workflow_routing.session_template(row)
    submissions = await recruiting_store.list_submissions(session_id)
    return {
        "summaries": [
            s.model_dump() for s in await assessments.summaries(session_id, template)
        ],
        "submissions": [s.__dict__ for s in submissions],
    }


@router.get("/sessions/{session_id}/integrity")
async def recruiter_integrity(session_id: UUID, principal: PrincipalDep) -> dict:
    row = await authorized_session(session_id, principal)
    summary = await integrity.summarize(
        session_id, row["owner_subject"], await db.get_transcript(session_id)
    )
    return {
        "summary": summary.model_dump(),
        "events": await recruiting_store.list_events(session_id)
        if summary.monitoring_consented
        else [],
        "identity_checks": await recruiting_store.list_identity_checks(session_id),
    }


@router.post("/sessions/{session_id}/identity")
async def recruiter_identity(
    session_id: UUID, req: IdentityCheckRequest, principal: PrincipalDep
) -> dict:
    row = await authorized_session(session_id, principal)
    await recruiting_store.add_identity_check(
        session_id, {**req.model_dump(), "recorded_by": principal.subject}
    )
    await _audit(principal, row, "session.identity", {"provider": req.provider, "status": req.status})
    await webhooks.emit_safely(
        row["owner_subject"],
        "integrity.identity_recorded",
        webhooks.session_payload(row, identity_status=req.status, provider=req.provider),
    )
    return {"recorded": True, "status": req.status}


@router.post("/sessions/{session_id}/identity/verification")
async def recruiter_start_identity(session_id: UUID, principal: PrincipalDep) -> dict:
    row = await authorized_session(session_id, principal)
    try:
        started = await identity_providers.start_verification(
            session_id, row, principal.subject
        )
    except identity_providers.IdentityProviderError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    await _audit(
        principal,
        row,
        "session.identity_requested",
        {"reference": started["reference"]},
    )
    return started


@router.post("/integrations/identity/veriff")
async def identity_decision_webhook(request: Request) -> dict:
    body = await request.body()
    try:
        return await identity_providers.handle_veriff_decision(
            body, {key.lower(): value for key, value in request.headers.items()}
        )
    except identity_providers.IdentityProviderError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@router.get("/analytics/fairness")
async def fairness_report(
    principal: PrincipalDep, dimension: str = "gender", template_id: str | None = None
) -> dict:
    if not (principal.has_role("owner") or principal.has_role("approver")):
        raise HTTPException(
            status_code=403, detail="owner or approver role is required"
        )
    try:
        return await fairness.report(principal.subject, dimension, template_id)
    except fairness.FairnessError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/ats/sync-jobs")
async def ats_sync_jobs(principal: PrincipalDep) -> dict:
    return {"jobs": await ats_connectors.list_jobs(principal.subject)}


@router.post("/ats/sync-jobs/dispatch")
async def dispatch_ats_sync(principal: PrincipalDep) -> dict:
    if not principal.has_role("owner"):
        raise HTTPException(status_code=403, detail="owner role is required")
    return await ats_connectors.dispatch_due()


@router.get("/sessions/{session_id}/stage")
async def recruiter_stage(session_id: UUID, principal: PrincipalDep) -> dict:
    row = await authorized_session(session_id, principal)
    return {
        "stage": pipeline.current_stage(row),
        "allowed_next": sorted(
            pipeline.TRANSITIONS.get(pipeline.current_stage(row), frozenset())
            - pipeline.SYSTEM_STAGES
        ),
        "history": await recruiting_store.stage_history(session_id),
    }


@router.put("/sessions/{session_id}/stage")
async def recruiter_set_stage(
    session_id: UUID, req: StageUpdateRequest, principal: PrincipalDep
) -> dict:
    row = await authorized_session(session_id, principal)
    try:
        stage = await pipeline.change_stage(
            session_id, row, req.stage, actor=principal.subject, note=req.note
        )
    except pipeline.StageError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    await _audit(principal, row, "session.stage", {"stage": stage})
    return {"stage": stage}


@router.put("/sessions/{session_id}/ats-link")
async def recruiter_ats_link(
    session_id: UUID, req: AtsLinkRequest, principal: PrincipalDep
) -> dict:
    row = await authorized_session(session_id, principal)
    await recruiting_store.set_ats_link(
        session_id, req.system, req.candidate_id, req.application_id
    )
    await _audit(principal, row, "session.ats_link", {"system": req.system})
    return {"linked": True, **req.model_dump()}


@router.post("/webhooks")
async def create_webhook(req: WebhookCreateRequest, principal: PrincipalDep) -> dict:
    if not principal.has_role("owner"):
        raise HTTPException(status_code=403, detail="owner role is required")
    try:
        return await webhooks.subscribe(principal.subject, req.url, req.events)
    except webhooks.WebhookError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/webhooks")
async def list_webhooks(principal: PrincipalDep) -> list[dict]:
    return [
        {key: value for key, value in sub.items() if key != "secret"}
        for sub in await recruiting_store.list_subscriptions(principal.subject)
    ]


@router.delete("/webhooks/{subscription_id}")
async def delete_webhook(subscription_id: str, principal: PrincipalDep) -> dict:
    if not await recruiting_store.deactivate_subscription(principal.subject, subscription_id):
        raise HTTPException(status_code=404, detail="unknown webhook")
    return {"deactivated": True}


@router.get("/webhooks/deliveries")
async def list_webhook_deliveries(principal: PrincipalDep) -> list[dict]:
    return await recruiting_store.list_deliveries(principal.subject)


@router.post("/webhooks/deliveries/dispatch")
async def dispatch_webhooks(principal: PrincipalDep) -> dict:
    if not principal.has_role("owner"):
        raise HTTPException(status_code=403, detail="owner role is required")
    return await webhooks.dispatch_due()


@router.post("/screening/resume")
async def screen_resume(req: ResumeScreenRequest, principal: PrincipalDep) -> dict:
    return role_builder.screen_resume(req.job_description, req.resume_text)


@router.post("/templates/drafts/from-jd")
async def template_from_jd(req: JdTemplateRequest, principal: PrincipalDep) -> dict:
    try:
        snapshot = role_builder.template_from_jd(
            req.job_description, title=req.title, role=req.role
        )
    except role_builder.RoleBuilderError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    response: dict[str, Any] = {
        "template": snapshot.model_dump(mode="json"),
        "source": "deterministic_taxonomy",
        "requires_approval": True,
    }
    if req.create_workflow:
        if not principal.has_role("author"):
            raise HTTPException(status_code=403, detail="author role is required")
        draft = WorkflowDraft(
            name=(req.workflow_name or snapshot.title)[:120],
            description="Generated from a job description; review before approval.",
            template_id=snapshot.id,
            custom_template=snapshot,
        )
        record = await workflow_store.create_workflow(
            owner_subject=principal.subject, draft=draft, actor=principal.subject
        )
        response["workflow_id"] = str(record.workflow_id)
    return response


__all__ = ["router"]
