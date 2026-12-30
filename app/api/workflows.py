"""Workflow API: runs, cancellation, definitions and outbox endpoints.

Read endpoints require any authenticated user; mutating endpoints require an
operator/admin.  Outbox claim/ack/fail are intended for the external delivery
consumer (OpenClaw bot) and always enforce the one-time lease token.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.helpers import api_response, audit
from app.core.auth_v2 import require_auth, require_operator
from app.db.base import get_db
from app.db.models import WorkflowDefinition
from app.services import workflow_engine as svc

router = APIRouter(prefix="/api/v2/workflows", tags=["工作流引擎"])


class StartWorkflowPayload(BaseModel):
    report_date: Optional[str] = Field(default=None, description="YYYY-MM-DD")
    idempotency_key: Optional[str] = Field(default=None, max_length=255)
    rerun_of: Optional[str] = Field(default=None, max_length=64)
    reason: Optional[str] = Field(default=None, max_length=2000)


class CancelWorkflowPayload(BaseModel):
    reason: Optional[str] = Field(default=None, max_length=2000)


class ClaimOutboxPayload(BaseModel):
    destination: str = Field(default="", max_length=64)
    lease_seconds: int = Field(default=svc.DEFAULT_OUTBOX_LEASE_SECONDS, ge=5, le=3600)
    limit: int = Field(default=1, ge=1, le=20)


class AckOutboxPayload(BaseModel):
    lease_token: str = Field(min_length=1, max_length=256)
    external_ref: str = Field(default="", max_length=255)


class FailOutboxPayload(BaseModel):
    lease_token: str = Field(min_length=1, max_length=256)
    error: str = Field(default="", max_length=4000)
    retryable: bool = True


def _actor(user: Dict[str, Any]) -> str:
    return str(user.get("username") or user.get("id") or "user")


def _workflow_http_error(exc: svc.WorkflowError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": exc.message})


@router.get("/definitions")
def list_definitions(request: Request, db: Session = Depends(get_db)):
    require_auth(request, db)
    rows = db.query(WorkflowDefinition).order_by(WorkflowDefinition.workflow_key.asc(), WorkflowDefinition.version.desc()).all()
    return api_response(data={"items": [svc.definition_to_dict(r) for r in rows]})


@router.get("/runs")
def list_runs(
    request: Request,
    status: str = Query(""),
    workflow_key: str = Query(""),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    require_auth(request, db)
    items = svc.list_workflow_runs(db, status=status, workflow_key=workflow_key, limit=limit, offset=offset)
    return api_response(data={"items": items, "count": len(items)})


@router.post("/daily-vitals/runs")
def start_daily_vitals(request: Request, payload: StartWorkflowPayload, db: Session = Depends(get_db)):
    user = require_operator(request, db)
    try:
        run, created = svc.start_daily_vitals_run(
            db,
            report_date=payload.report_date,
            actor=_actor(user),
            trigger_type="rerun" if payload.rerun_of else "manual",
            idempotency_key=payload.idempotency_key,
            rerun_of=payload.rerun_of,
            reason=payload.reason,
        )
    except svc.WorkflowError as exc:
        raise _workflow_http_error(exc)
    if created:
        audit(
            "workflow.start_daily_vitals",
            "workflow_run",
            run.id,
            f"report_date={run.input_json.get('report_date')} trigger={run.trigger_type} actor={_actor(user)}",
        )
    return api_response(
        data={"created": created, "run": svc.run_to_dict(run, db=db, include_steps=True)},
        message="已创建运行" if created else "幂等复用已有运行",
    )


@router.get("/runs/{run_id}")
def get_run(run_id: str, request: Request, db: Session = Depends(get_db)):
    require_auth(request, db)
    data = svc.get_workflow_run(db, run_id, include_steps=True)
    if data is None:
        raise HTTPException(status_code=404, detail="Workflow run not found")
    return api_response(data=data)


@router.post("/runs/{run_id}/cancel")
def cancel_run(run_id: str, request: Request, payload: Optional[CancelWorkflowPayload] = None, db: Session = Depends(get_db)):
    user = require_operator(request, db)
    try:
        run = svc.request_cancel(
            db,
            run_id,
            actor=_actor(user),
            reason=(payload.reason if payload else "") or "",
        )
    except svc.WorkflowError as exc:
        raise _workflow_http_error(exc)
    audit("workflow.cancel_run", "workflow_run", run_id, f"actor={_actor(user)} reason={(payload.reason if payload else '') or ''}")
    return api_response(data=svc.run_to_dict(run, db=db, include_steps=True))


# ---------------------------------------------------------------------------
# Outbox consumer endpoints (engine consumers / OpenClaw delivery bot)
# ---------------------------------------------------------------------------

@router.get("/outbox")
def list_outbox(
    request: Request,
    status: str = Query(""),
    destination: str = Query(""),
    run_id: str = Query(""),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    require_auth(request, db)
    items = svc.list_outbox(db, status=status, destination=destination, run_id=run_id, limit=limit, offset=offset)
    return api_response(data={"items": items, "count": len(items)})


@router.post("/outbox/claim")
def claim_outbox(request: Request, payload: ClaimOutboxPayload, db: Session = Depends(get_db)):
    user = require_operator(request, db)
    worker_id = f"http:{_actor(user)}"
    items = svc.claim_outbox(
        db,
        worker_id=worker_id,
        destination=payload.destination,
        lease_seconds=payload.lease_seconds,
        limit=payload.limit,
    )
    return api_response(data={"items": items, "count": len(items)})


@router.post("/outbox/{outbox_id}/ack")
def ack_outbox(outbox_id: str, request: Request, payload: AckOutboxPayload, db: Session = Depends(get_db)):
    user = require_operator(request, db)
    try:
        item = svc.ack_outbox(
            db,
            outbox_id,
            lease_token=payload.lease_token,
            external_ref=payload.external_ref,
            actor=_actor(user),
        )
    except svc.WorkflowError as exc:
        raise _workflow_http_error(exc)
    audit("workflow.outbox_ack", "workflow_outbox", outbox_id, f"actor={_actor(user)} external_ref={payload.external_ref}")
    return api_response(data={"outbox": item})


@router.post("/outbox/{outbox_id}/fail")
def fail_outbox(outbox_id: str, request: Request, payload: FailOutboxPayload, db: Session = Depends(get_db)):
    user = require_operator(request, db)
    try:
        item = svc.fail_outbox(
            db,
            outbox_id,
            lease_token=payload.lease_token,
            error=payload.error,
            retryable=payload.retryable,
        )
    except svc.WorkflowError as exc:
        raise _workflow_http_error(exc)
    audit("workflow.outbox_fail", "workflow_outbox", outbox_id, f"actor={_actor(user)} retryable={payload.retryable}")
    return api_response(data={"outbox": item})
