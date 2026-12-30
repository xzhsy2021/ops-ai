"""Durable workflow engine: definitions, runs, steps, leases, fencing, outbox, and worker.

State is persisted in SQLAlchemy models (WorkflowDefinition / WorkflowRun /
WorkflowStepRun / WorkflowOutbox).  Every step is claimed with an atomic
conditional UPDATE that bumps 'fencing_token'; all later writes require the
same token, so a stale worker can never overwrite a newer owner's state.
Outbox delivery leases store only the SHA-256 digest of the lease token; the
raw token is returned to the claimer exactly once.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import socket
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from sqlalchemy import or_, update
from sqlalchemy.exc import IntegrityError

from app.db.models import (
    InspectionTierSchedule,
    OperationJob,
    ReportArtifact,
    WorkflowDefinition,
    WorkflowOutbox,
    WorkflowRun,
    WorkflowStepRun,
)

logger = logging.getLogger(__name__)

WORKFLOW_KEY = "daily-vitals"
WORKFLOW_VERSION = 1
DAILY_VITALS_TOOL = "ops.inspection.run_daily_vitals"
DAILY_VITALS_CONFIRM_TEXT = f"CONFIRM {DAILY_VITALS_TOOL}"
NOTIFY_DESTINATION = "openclaw_matrix"
NOTIFY_EVENT_TYPE = "daily_vitals.report_ready"

TERMINAL_RUN_STATUSES = {"SUCCEEDED", "FAILED", "PARTIAL", "CANCELLED"}
ACTIVE_RUN_STATUSES = ("PENDING", "RUNNING", "WAITING_EXTERNAL", "CANCELLING")
TERMINAL_STEP_STATUSES = {"SUCCEEDED", "FAILED", "CANCELLED"}

DEFAULT_RUN_LEASE_SECONDS = 60
DEFAULT_OUTBOX_LEASE_SECONDS = 300
DEFAULT_OUTBOX_MAX_ATTEMPTS = 5
DEFAULT_OUTBOX_RETRY_BASE_SECONDS = 30
DEFAULT_OUTBOX_RETRY_MAX_SECONDS = 3600

# Built-in immutable topology for daily-vitals v1.  Changing it requires a new
# version (and digest) so existing runs keep replaying against their original
# definition.
BUILTIN_DEFINITION: Dict[str, Any] = {
    "workflow_key": WORKFLOW_KEY,
    "version": WORKFLOW_VERSION,
    "title": "每日综合巡检（daily-vitals）",
    "steps": [
        {
            "step_key": "collect",
            "step_type": "tool_job",
            "tool": DAILY_VITALS_TOOL,
            "max_attempts": 1,
        },
        {
            "step_key": "accept",
            "step_type": "verify_archive",
            "max_attempts": 1,
        },
        {
            "step_key": "notify",
            "step_type": "outbox",
            "destination": NOTIFY_DESTINATION,
            "event_type": NOTIFY_EVENT_TYPE,
            "max_attempts": 1,
        },
    ],
    "outbox": {
        "destination": NOTIFY_DESTINATION,
        "event_type": NOTIFY_EVENT_TYPE,
        "max_attempts": DEFAULT_OUTBOX_MAX_ATTEMPTS,
    },
}


class WorkflowError(Exception):
    """Domain error carrying an HTTP status and stable machine code."""

    def __init__(self, message: str, code: str = "WORKFLOW_ERROR", status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _naive(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def definition_digest(schema: Dict[str, Any]) -> str:
    return _sha256_text(_canonical_json(schema))


# ---------------------------------------------------------------------------
# Serialization (never exposes lease_token_hash)
# ---------------------------------------------------------------------------

def definition_to_dict(row: WorkflowDefinition) -> Dict[str, Any]:
    return {
        "id": row.id,
        "workflow_key": row.workflow_key,
        "version": row.version,
        "digest": row.digest,
        "schema": row.schema_json or {},
        "enabled": bool(row.enabled),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def step_to_dict(step: WorkflowStepRun) -> Dict[str, Any]:
    return {
        "id": step.id,
        "run_id": step.run_id,
        "step_key": step.step_key,
        "step_type": step.step_type,
        "step_order": step.step_order,
        "status": step.status,
        "attempt": step.attempt or 0,
        "max_attempts": step.max_attempts or 1,
        "available_at": _iso(step.available_at),
        "lease_owner": step.lease_owner,
        "lease_expires_at": _iso(step.lease_expires_at),
        "fencing_token": step.fencing_token or 0,
        "input_digest": step.input_digest,
        "input": step.input_json or {},
        "output": step.output_json or {},
        "external_kind": step.external_kind,
        "external_id": step.external_id,
        "error": step.error,
        "created_at": _iso(step.created_at),
        "started_at": _iso(step.started_at),
        "finished_at": _iso(step.finished_at),
        "updated_at": _iso(step.updated_at),
    }


def outbox_to_dict(row: WorkflowOutbox) -> Dict[str, Any]:
    return {
        "id": row.id,
        "event_key": row.event_key,
        "run_id": row.run_id,
        "step_key": row.step_key,
        "destination": row.destination,
        "event_type": row.event_type,
        "payload": row.payload_json or {},
        "status": row.status,
        "attempts": row.attempts or 0,
        "max_attempts": row.max_attempts or 0,
        "next_attempt_at": _iso(row.next_attempt_at),
        "lease_owner": row.lease_owner,
        "lease_expires_at": _iso(row.lease_expires_at),
        "external_ref": row.external_ref,
        "last_error": row.last_error,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
        "confirmed_at": _iso(row.confirmed_at),
    }


def run_to_dict(run: WorkflowRun, *, db=None, include_steps: bool = False) -> Dict[str, Any]:
    data: Dict[str, Any] = {
        "id": run.id,
        "workflow_key": run.workflow_key,
        "workflow_version": run.workflow_version,
        "definition_digest": run.definition_digest,
        "idempotency_key": run.idempotency_key,
        "trigger_type": run.trigger_type,
        "trigger_actor": run.trigger_actor,
        "rerun_of": run.rerun_of,
        "reason": run.reason,
        "input": run.input_json or {},
        "status": run.status,
        "current_step_key": run.current_step_key,
        "cancel_requested": bool(run.cancel_requested),
        "cancel_reason": run.cancel_reason,
        "error": run.error,
        "result": run.result_json or {},
        "created_at": _iso(run.created_at),
        "started_at": _iso(run.started_at),
        "finished_at": _iso(run.finished_at),
        "updated_at": _iso(run.updated_at),
    }
    if include_steps and db is not None:
        steps = (
            db.query(WorkflowStepRun)
            .filter(WorkflowStepRun.run_id == run.id)
            .order_by(WorkflowStepRun.step_order.asc())
            .all()
        )
        outbox = (
            db.query(WorkflowOutbox)
            .filter(WorkflowOutbox.run_id == run.id)
            .order_by(WorkflowOutbox.created_at.asc())
            .all()
        )
        data["steps"] = [step_to_dict(s) for s in steps]
        data["outbox"] = [outbox_to_dict(o) for o in outbox]
    return data


# ---------------------------------------------------------------------------
# Definition bootstrap
# ---------------------------------------------------------------------------

def ensure_builtin_workflow_definition(db) -> WorkflowDefinition:
    digest = definition_digest(BUILTIN_DEFINITION)
    row = (
        db.query(WorkflowDefinition)
        .filter(
            WorkflowDefinition.workflow_key == WORKFLOW_KEY,
            WorkflowDefinition.version == WORKFLOW_VERSION,
        )
        .first()
    )
    if row is not None:
        return row
    row = WorkflowDefinition(
        workflow_key=WORKFLOW_KEY,
        version=WORKFLOW_VERSION,
        digest=digest,
        schema_json=BUILTIN_DEFINITION,
        enabled=True,
        created_at=_utcnow(),
        updated_at=_utcnow(),
    )
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        row = (
            db.query(WorkflowDefinition)
            .filter(
                WorkflowDefinition.workflow_key == WORKFLOW_KEY,
                WorkflowDefinition.version == WORKFLOW_VERSION,
            )
            .first()
        )
    return row


# ---------------------------------------------------------------------------
# Internal worker context (trusted, least-privilege orchestration identity)
# ---------------------------------------------------------------------------

def _worker_context():
    from app.services.tool_context import ToolContext

    return ToolContext(
        username="workflow-worker",
        user_id="",
        role="operator",
        is_admin=False,
        can_deploy=False,
        auth_type="workflow",
        scopes=["ops:read", "ops:write"],
        allow_write=True,
        allow_prod=False,
        client_name="workflow-engine",
    )


def resolve_report_date(db, value: Optional[str]) -> str:
    raw = (value or "").strip()
    if raw:
        try:
            parsed = datetime.strptime(raw, "%Y-%m-%d")
        except ValueError:
            raise WorkflowError("report_date 必须为 YYYY-MM-DD", "INVALID_REPORT_DATE", 400)
        if parsed.strftime("%Y-%m-%d") != raw:
            raise WorkflowError("report_date 必须为 YYYY-MM-DD", "INVALID_REPORT_DATE", 400)
        return raw
    tz_name = "Asia/Shanghai"
    try:
        schedule = (
            db.query(InspectionTierSchedule)
            .filter(InspectionTierSchedule.name == "daily-vitals")
            .first()
        )
        if schedule is not None and schedule.timezone:
            tz_name = schedule.timezone
    except Exception:
        pass
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo("Asia/Shanghai")
    return datetime.now(tz).strftime("%Y-%m-%d")


def _build_step_input(step_def: Dict[str, Any], report_date: str) -> Dict[str, Any]:
    step_key = step_def["step_key"]
    if step_key == "collect":
        return {
            "report_date": report_date,
            "tool": DAILY_VITALS_TOOL,
            "arguments": {
                "report_date": report_date,
                "confirm_text": DAILY_VITALS_CONFIRM_TEXT,
            },
        }
    return {"report_date": report_date}


def start_daily_vitals_run(
    db,
    *,
    report_date: Optional[str] = None,
    actor: str = "system",
    trigger_type: str = "auto",
    idempotency_key: Optional[str] = None,
    rerun_of: Optional[str] = None,
    reason: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Tuple[WorkflowRun, bool]:
    """Create (or idempotently reuse) a daily-vitals workflow run.

    'auto' starts use the deterministic key 'daily-vitals:v1:auto:<date>' so
    repeated triggers for the same day reuse the same run.  Manual/rerun starts
    require a new key; 'rerun_of' additionally requires a non-empty reason.
    """
    now = _naive(now) or _utcnow()
    report_date = resolve_report_date(db, report_date)
    rerun_of = (rerun_of or "").strip() or None
    reason = (reason or "").strip() or None
    if rerun_of:
        parent = db.query(WorkflowRun).filter(WorkflowRun.id == rerun_of).first()
        if parent is None:
            raise WorkflowError("rerun_of 指定的运行不存在", "RERUN_NOT_FOUND", 404)
        if parent.workflow_key != WORKFLOW_KEY:
            raise WorkflowError("rerun_of 不是 daily-vitals 运行", "RERUN_INVALID", 400)
        if not reason:
            raise WorkflowError("补跑必须提供 reason", "REASON_REQUIRED", 400)
        if trigger_type in ("auto", "manual", "api", "tool"):
            trigger_type = "rerun"
    trigger_type = (trigger_type or "manual").strip() or "manual"
    key = (idempotency_key or "").strip()
    if not key:
        if rerun_of or trigger_type not in ("auto",):
            key = (
                f"{WORKFLOW_KEY}:v{WORKFLOW_VERSION}:{trigger_type}:{report_date}:"
                f"{uuid.uuid4().hex[:12]}"
            )
        else:
            key = f"{WORKFLOW_KEY}:v{WORKFLOW_VERSION}:auto:{report_date}"
    if len(key) > 255:
        raise WorkflowError("idempotency_key 过长（最多 255 字符）", "IDEMPOTENCY_KEY_TOO_LONG", 400)

    existing = db.query(WorkflowRun).filter(WorkflowRun.idempotency_key == key).first()
    if existing is not None:
        if existing.workflow_key != WORKFLOW_KEY:
            raise WorkflowError("idempotency_key 已被其他工作流占用", "IDEMPOTENCY_CONFLICT", 409)
        return existing, False

    defn = ensure_builtin_workflow_definition(db)
    run = WorkflowRun(
        id=uuid.uuid4().hex,
        workflow_key=WORKFLOW_KEY,
        workflow_version=WORKFLOW_VERSION,
        definition_digest=defn.digest,
        idempotency_key=key,
        trigger_type=trigger_type,
        trigger_actor=(actor or "system")[:160],
        rerun_of=rerun_of,
        reason=reason,
        input_json={"report_date": report_date},
        status="PENDING",
        current_step_key=None,
        cancel_requested=False,
        result_json={},
        created_at=now,
        updated_at=now,
    )
    db.add(run)
    db.flush()
    steps = BUILTIN_DEFINITION["steps"]
    first_key = steps[0]["step_key"]
    run.current_step_key = first_key
    for order, step_def in enumerate(steps):
        step_input = _build_step_input(step_def, report_date)
        db.add(
            WorkflowStepRun(
                id=uuid.uuid4().hex,
                run_id=run.id,
                step_key=step_def["step_key"],
                step_type=step_def["step_type"],
                step_order=order,
                status="PENDING",
                attempt=0,
                max_attempts=int(step_def.get("max_attempts", 1) or 1),
                available_at=now,
                lease_owner=None,
                lease_expires_at=None,
                fencing_token=0,
                idempotency_key=f"{run.id}:{step_def['step_key']}",
                input_digest=_sha256_text(_canonical_json(step_input)),
                input_json=step_input,
                output_json={},
                external_kind=None,
                external_id=None,
                created_at=now,
                updated_at=now,
            )
        )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.query(WorkflowRun).filter(WorkflowRun.idempotency_key == key).first()
        if existing is not None:
            if existing.workflow_key != WORKFLOW_KEY:
                raise WorkflowError("idempotency_key 已被其他工作流占用", "IDEMPOTENCY_CONFLICT", 409)
            return existing, False
        raise
    db.refresh(run)
    return run, True


# ---------------------------------------------------------------------------
# Read helpers
# ---------------------------------------------------------------------------

def get_workflow_run(db, run_id: str, *, include_steps: bool = True) -> Optional[Dict[str, Any]]:
    run = db.query(WorkflowRun).filter(WorkflowRun.id == run_id).first()
    if run is None:
        return None
    return run_to_dict(run, db=db, include_steps=include_steps)


def list_workflow_runs(
    db,
    *,
    status: str = "",
    workflow_key: str = "",
    limit: int = 50,
    offset: int = 0,
) -> List[Dict[str, Any]]:
    query = db.query(WorkflowRun)
    if status:
        query = query.filter(WorkflowRun.status == status)
    if workflow_key:
        query = query.filter(WorkflowRun.workflow_key == workflow_key)
    limit = max(1, min(int(limit or 50), 200))
    offset = max(0, int(offset or 0))
    rows = (
        query.order_by(WorkflowRun.created_at.desc(), WorkflowRun.id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    return [run_to_dict(r) for r in rows]


def list_outbox(
    db,
    *,
    status: str = "",
    destination: str = "",
    run_id: str = "",
    limit: int = 50,
    offset: int = 0,
) -> List[Dict[str, Any]]:
    query = db.query(WorkflowOutbox)
    if status:
        query = query.filter(WorkflowOutbox.status == status)
    if destination:
        query = query.filter(WorkflowOutbox.destination == destination)
    if run_id:
        query = query.filter(WorkflowOutbox.run_id == run_id)
    limit = max(1, min(int(limit or 50), 200))
    offset = max(0, int(offset or 0))
    rows = (
        query.order_by(WorkflowOutbox.created_at.desc(), WorkflowOutbox.id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    return [outbox_to_dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Claim / fencing primitives
# ---------------------------------------------------------------------------

def _claim_step(
    db,
    step: WorkflowStepRun,
    *,
    worker_id: str,
    lease_seconds: int,
    now: datetime,
) -> bool:
    """Atomically claim a step lease and bump its fencing token."""
    expected_status = step.status
    expected_fence = int(step.fencing_token or 0)
    new_fence = expected_fence + 1
    lease_until = now + timedelta(seconds=int(lease_seconds or DEFAULT_RUN_LEASE_SECONDS))
    values: Dict[str, Any] = {
        "fencing_token": new_fence,
        "lease_owner": worker_id,
        "lease_expires_at": lease_until,
        "updated_at": now,
    }
    if expected_status in ("PENDING", "RETRY_WAIT"):
        values["status"] = "RUNNING"
        values["attempt"] = int(step.attempt or 0) + 1
        if step.started_at is None:
            values["started_at"] = now
    conditions = [
        WorkflowStepRun.id == step.id,
        WorkflowStepRun.status == expected_status,
        WorkflowStepRun.fencing_token == expected_fence,
        or_(
            WorkflowStepRun.lease_owner.is_(None),
            WorkflowStepRun.lease_expires_at.is_(None),
            WorkflowStepRun.lease_expires_at <= now,
        ),
    ]
    result = db.execute(
        update(WorkflowStepRun)
        .where(*conditions)
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return getattr(result, "rowcount", 0) == 1


def _fenced_step_update(
    db,
    step_id: str,
    fencing_token: int,
    worker_id: str,
    values: Dict[str, Any],
) -> bool:
    result = db.execute(
        update(WorkflowStepRun)
        .where(
            WorkflowStepRun.id == step_id,
            WorkflowStepRun.fencing_token == int(fencing_token),
            WorkflowStepRun.lease_owner == worker_id,
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    return getattr(result, "rowcount", 0) == 1


def _release_step_lease(db, step: WorkflowStepRun, worker_id: str, now: datetime) -> bool:
    ok = _fenced_step_update(
        db,
        step.id,
        int(step.fencing_token or 0),
        worker_id,
        {"lease_owner": None, "lease_expires_at": None, "updated_at": now},
    )
    if ok:
        db.commit()
    else:
        db.rollback()
    return ok


# ---------------------------------------------------------------------------
# Step processing helpers
# ---------------------------------------------------------------------------

def _deterministic_job_id(step: WorkflowStepRun) -> str:
    return "wf" + _sha256_text(step.idempotency_key)[:30]


def _extract_job_result(job: Optional[OperationJob]) -> Optional[Dict[str, Any]]:
    if job is None:
        return None
    raw = job.result_json or {}
    if isinstance(raw, dict) and isinstance(raw.get("result"), dict):
        return raw["result"]
    return None


def _validate_collect_result(result: Any, expected_date: str) -> Tuple[Optional[Dict[str, Any]], str]:
    if not isinstance(result, dict) or not result:
        return None, "collect 任务未返回有效结果"
    if result.get("ok") is not True:
        return None, f"collect 任务未成功: ok={result.get('ok')!r}"
    status = str(result.get("status") or "")
    if status not in ("success", "high_alert"):
        return None, f"collect 任务状态异常: {status or 'missing'}"
    report_date = str(result.get("report_date") or "")
    if report_date and report_date != expected_date:
        return None, f"collect 报告日期不一致: {report_date} != {expected_date}"
    summary = result.get("summary") if isinstance(result.get("summary"), dict) else {}
    try:
        ok_count = int(result.get("ok_count") if result.get("ok_count") is not None else summary.get("ok_count"))
        failed_count = int(
            result.get("failed_count") if result.get("failed_count") is not None else summary.get("failed_count")
        )
    except (TypeError, ValueError):
        return None, "collect 结果缺少有效的 ok_count/failed_count"
    if ok_count <= 0:
        return None, "collect 未成功巡检任何服务器 (ok_count<=0)"
    if failed_count != 0:
        return None, f"collect 存在失败服务器 (failed_count={failed_count})"
    if summary and ("ok_count" in summary or "failed_count" in summary):
        try:
            s_ok = int(summary.get("ok_count", 0))
            s_failed = int(summary.get("failed_count", 0))
        except (TypeError, ValueError):
            return None, "collect summary 计数非法"
        if s_ok != ok_count or s_failed != failed_count:
            return None, "collect 结果与 summary 计数不一致"
    return {
        "status": status,
        "report_date": report_date or expected_date,
        "ok_count": ok_count,
        "failed_count": failed_count,
        "high_count": int(result.get("high_count") or 0),
        "medium_count": int(result.get("medium_count") or 0),
        "login_failures_total": int(result.get("login_failures_total") or 0),
        "banned_ips_total": int(result.get("banned_ips_total") or 0),
        "server_count": int(summary.get("server_count") or result.get("server_count") or ok_count),
        "archive": result.get("archive") if isinstance(result.get("archive"), dict) else {},
    }, ""


def _fail_step_and_run(
    db,
    step: WorkflowStepRun,
    worker_id: str,
    error: str,
    now: datetime,
) -> bool:
    fencing = int(step.fencing_token or 0)
    error = (str(error) or "workflow step failed")[:4000]
    ok = _fenced_step_update(
        db,
        step.id,
        fencing,
        worker_id,
        {
            "status": "FAILED",
            "error": error,
            "finished_at": now,
            "lease_owner": None,
            "lease_expires_at": None,
            "updated_at": now,
        },
    )
    if not ok:
        db.rollback()
        return False
    run = db.query(WorkflowRun).filter(WorkflowRun.id == step.run_id).first()
    if run is None:
        db.rollback()
        return False
    if run.cancel_requested:
        run.status = "CANCELLED"
    else:
        run.status = "FAILED"
    run.error = error
    run.current_step_key = step.step_key
    run.finished_at = now
    run.updated_at = now
    db.commit()
    return True


def _complete_step_and_advance(
    db,
    step: WorkflowStepRun,
    worker_id: str,
    output: Dict[str, Any],
    now: datetime,
) -> bool:
    fencing = int(step.fencing_token or 0)
    ok = _fenced_step_update(
        db,
        step.id,
        fencing,
        worker_id,
        {
            "status": "SUCCEEDED",
            "output_json": output,
            "finished_at": now,
            "lease_owner": None,
            "lease_expires_at": None,
            "updated_at": now,
            "error": None,
        },
    )
    if not ok:
        db.rollback()
        return False
    run = db.query(WorkflowRun).filter(WorkflowRun.id == step.run_id).first()
    if run is None:
        db.rollback()
        return False
    if run.cancel_requested:
        _cancel_downstream(db, run, now)
        run.status = "CANCELLED"
        run.current_step_key = step.step_key
        run.finished_at = now
        run.updated_at = now
        run.result_json = {**(run.result_json or {}), "cancelled_after_step": step.step_key}
        db.commit()
        return True
    nxt = (
        db.query(WorkflowStepRun)
        .filter(WorkflowStepRun.run_id == run.id, WorkflowStepRun.step_order > step.step_order)
        .order_by(WorkflowStepRun.step_order.asc())
        .first()
    )
    if nxt is None:
        run.status = "SUCCEEDED"
        run.finished_at = now
        run.updated_at = now
        run.result_json = {**(run.result_json or {}), "last_step": step.step_key}
    else:
        nxt.status = "PENDING"
        nxt.available_at = now
        nxt.updated_at = now
        run.current_step_key = nxt.step_key
        run.status = "RUNNING"
        if run.started_at is None:
            run.started_at = now
        run.updated_at = now
    db.commit()
    return True


def _cancel_downstream(db, run: WorkflowRun, now: datetime, *, exclude_step_id: Optional[str] = None) -> None:
    query = db.query(WorkflowStepRun).filter(
        WorkflowStepRun.run_id == run.id,
        WorkflowStepRun.status.in_(["PENDING", "RETRY_WAIT"]),
    )
    if exclude_step_id:
        query = query.filter(WorkflowStepRun.id != exclude_step_id)
    for other in query.all():
        other.status = "CANCELLED"
        other.finished_at = now
        other.lease_owner = None
        other.lease_expires_at = None
        other.updated_at = now
    for ob in (
        db.query(WorkflowOutbox)
        .filter(WorkflowOutbox.run_id == run.id, WorkflowOutbox.status == "PENDING")
        .all()
    ):
        ob.status = "CANCELLED"
        ob.last_error = "cancelled before delivery"
        ob.updated_at = now


def _finalize_cancel(
    db,
    run: WorkflowRun,
    now: datetime,
    *,
    extra: Optional[Dict[str, Any]] = None,
) -> None:
    _cancel_downstream(db, run, now)
    run.status = "CANCELLED"
    run.finished_at = run.finished_at or now
    run.updated_at = now
    run.result_json = {**(run.result_json or {}), "cancelled": True, **(extra or {})}
    db.commit()


def _finish_cancel_step(
    db,
    step: WorkflowStepRun,
    worker_id: str,
    now: datetime,
    *,
    step_status: str = "CANCELLED",
    output: Optional[Dict[str, Any]] = None,
    error: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> bool:
    fencing = int(step.fencing_token or 0)
    values: Dict[str, Any] = {
        "status": step_status,
        "finished_at": now,
        "lease_owner": None,
        "lease_expires_at": None,
        "updated_at": now,
    }
    if output is not None:
        values["output_json"] = output
    if error is not None:
        values["error"] = error[:4000]
    ok = _fenced_step_update(db, step.id, fencing, worker_id, values)
    if not ok:
        db.rollback()
        return False
    run = db.query(WorkflowRun).filter(WorkflowRun.id == step.run_id).first()
    if run is None:
        db.rollback()
        return False
    run.cancel_requested = True
    _cancel_downstream(db, run, now)
    run.status = "CANCELLED"
    run.current_step_key = step.step_key
    run.finished_at = now
    run.updated_at = now
    run.result_json = {
        **(run.result_json or {}),
        "cancelled": True,
        "cancelled_step": step.step_key,
        **(extra or {}),
    }
    db.commit()
    return True


def _verify_artifact(db, artifact_id: Any, fmt: str, report_date: str) -> Dict[str, Any]:
    if not artifact_id or not isinstance(artifact_id, str):
        raise WorkflowError(f"归档缺少 {fmt} 报告 ID", "ARCHIVE_MISSING", 422)
    art = db.query(ReportArtifact).filter(ReportArtifact.id == artifact_id).first()
    if art is None:
        raise WorkflowError(f"{fmt} 报告归档记录不存在: {artifact_id}", "ARCHIVE_NOT_FOUND", 422)
    if art.report_type != "security_daily":
        raise WorkflowError(f"{fmt} 报告类型不是 security_daily", "ARCHIVE_TYPE_INVALID", 422)
    if str(art.target_id or "") != report_date:
        raise WorkflowError(f"{fmt} 报告日期不匹配: {art.target_id} != {report_date}", "ARCHIVE_DATE_MISMATCH", 422)
    if art.status != "ready":
        raise WorkflowError(f"{fmt} 报告状态不是 ready: {art.status}", "ARCHIVE_NOT_READY", 422)
    if str(art.format or "").lower() != fmt:
        raise WorkflowError(f"报告格式不匹配: {art.format} != {fmt}", "ARCHIVE_FORMAT_MISMATCH", 422)
    if not art.file_path:
        raise WorkflowError(f"{fmt} 报告缺少文件路径", "ARCHIVE_FILE_MISSING", 422)
    path = Path(art.file_path)
    if not path.is_file():
        raise WorkflowError(f"{fmt} 报告文件不存在: {path}", "ARCHIVE_FILE_MISSING", 422)
    size = path.stat().st_size
    if size <= 0:
        raise WorkflowError(f"{fmt} 报告文件为空", "ARCHIVE_FILE_EMPTY", 422)
    stored_size = int(art.size_bytes or 0)
    if stored_size != size:
        raise WorkflowError(
            f"{fmt} 报告大小不一致: artifact={stored_size} actual={size}",
            "ARCHIVE_SIZE_MISMATCH",
            422,
        )
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    stored_digest = str(art.sha256 or "").strip().lower()
    if not stored_digest or not hmac.compare_digest(stored_digest, digest):
        raise WorkflowError(f"{fmt} 报告 sha256 校验失败", "ARCHIVE_SHA256_MISMATCH", 422)
    return {
        "id": art.id,
        "format": fmt,
        "size_bytes": size,
        "sha256": digest,
    }


def _build_notify_payload(run: WorkflowRun, accept_output: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "event": NOTIFY_EVENT_TYPE,
        "workflow_key": run.workflow_key,
        "workflow_version": run.workflow_version,
        "run_id": run.id,
        "report_date": accept_output.get("report_date"),
        "status": accept_output.get("status"),
        "artifacts": {
            "md": accept_output.get("md"),
            "html": accept_output.get("html"),
        },
        "summary": {
            "server_count": int(accept_output.get("server_count") or 0),
            "ok_count": int(accept_output.get("ok_count") or 0),
            "failed_count": int(accept_output.get("failed_count") or 0),
            "high_count": int(accept_output.get("high_count") or 0),
            "medium_count": int(accept_output.get("medium_count") or 0),
            "login_failures_total": int(accept_output.get("login_failures_total") or 0),
            "banned_ips_total": int(accept_output.get("banned_ips_total") or 0),
        },
        "verified_at": accept_output.get("verified_at"),
    }


def _process_collect_dispatch(
    db, run: WorkflowRun, step: WorkflowStepRun, worker_id: str, now: datetime
) -> bool:
    from app.services import job_service
    from app.services.tool_registry import registry

    report_date = str((run.input_json or {}).get("report_date") or "")
    job_id = step.external_id or _deterministic_job_id(step)
    job = db.query(OperationJob).filter(OperationJob.id == job_id).first()
    if job is None:
        from app.services.tool_registry import ensure_builtin_registered
        ensure_builtin_registered()
        try:
            tool = registry.get(DAILY_VITALS_TOOL)
        except Exception:
            tool = None
        if tool is None:
            return _fail_step_and_run(db, step, worker_id, f"工具未注册: {DAILY_VITALS_TOOL}", now)
        args = {"report_date": report_date, "confirm_text": DAILY_VITALS_CONFIRM_TEXT}
        try:
            job_service.create_tool_job(
                db,
                tool_def=tool,
                arguments=args,
                ctx=_worker_context(),
                policy_result={
                    "allowed": True,
                    "source": "workflow_engine",
                    "workflow_key": run.workflow_key,
                    "workflow_run_id": run.id,
                },
                job_id=job_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("workflow collect create_tool_job failed run=%s", run.id)
            return _fail_step_and_run(db, step, worker_id, f"创建采集任务失败: {exc}", now)
    fencing = int(step.fencing_token or 0)
    # Persist the external link before starting the background job worker so a
    # crash/restart can always find and resume the same OperationJob.
    ok = _fenced_step_update(
        db,
        step.id,
        fencing,
        worker_id,
        {
            "status": "WAITING_EXTERNAL",
            "external_kind": "operation_job",
            "external_id": job_id,
            "lease_owner": None,
            "lease_expires_at": None,
            "updated_at": now,
        },
    )
    if not ok:
        db.rollback()
        return False
    run = db.query(WorkflowRun).filter(WorkflowRun.id == run.id).first()
    if run.cancel_requested:
        run.status = "CANCELLING"
    else:
        run.status = "WAITING_EXTERNAL"
    run.current_step_key = step.step_key
    if run.started_at is None:
        run.started_at = now
    run.updated_at = now
    db.commit()
    job_status = db.query(OperationJob.status).filter(OperationJob.id == job_id).scalar()
    if job_status in ("queued", "retrying"):
        try:
            job_service.start_job_worker(job_id)
        except Exception:  # noqa: BLE001
            logger.exception("workflow collect start_job_worker failed job=%s", job_id)
    return True


def _poll_collect(
    db, run: WorkflowRun, step: WorkflowStepRun, worker_id: str, now: datetime
) -> bool:
    from app.services import job_service

    report_date = str((run.input_json or {}).get("report_date") or "")
    job_id = step.external_id
    job = db.query(OperationJob).filter(OperationJob.id == job_id).first() if job_id else None
    if job is None:
        return _fail_step_and_run(db, step, worker_id, f"外部采集任务不存在: {job_id}", now)
    if job.status in ("queued", "retrying"):
        if job.status == "queued":
            try:
                job_service.start_job_worker(job.id)
            except Exception:  # noqa: BLE001
                logger.exception("workflow collect resume worker failed job=%s", job.id)
        return _release_step_lease(db, step, worker_id, now)
    if job.status == "running":
        return _release_step_lease(db, step, worker_id, now)
    if job.status == "success":
        result, error = _validate_collect_result(_extract_job_result(job), report_date)
        if result is None:
            return _fail_step_and_run(db, step, worker_id, error, now)
        output = {"job_id": job_id, **result}
        return _complete_step_and_advance(db, step, worker_id, output, now)
    if job.status in ("failed", "cancelled", "canceled"):
        return _fail_step_and_run(
            db,
            step,
            worker_id,
            f"采集任务终态 {job.status}: {job.error_message or ''}".strip(),
            now,
        )
    return _release_step_lease(db, step, worker_id, now)


def _process_accept(
    db, run: WorkflowRun, step: WorkflowStepRun, worker_id: str, now: datetime
) -> bool:
    report_date = str((run.input_json or {}).get("report_date") or "")
    collect = (
        db.query(WorkflowStepRun)
        .filter(WorkflowStepRun.run_id == run.id, WorkflowStepRun.step_key == "collect")
        .first()
    )
    try:
        if collect is None:
            raise WorkflowError("缺少 collect 步骤记录", "COLLECT_MISSING", 422)
        job_id = collect.external_id or (collect.output_json or {}).get("job_id")
        job = db.query(OperationJob).filter(OperationJob.id == job_id).first() if job_id else None
        if job is None:
            raise WorkflowError("采集任务不存在，无法验收", "COLLECT_NOT_FOUND", 422)
        if job.status != "success":
            raise WorkflowError(f"采集任务非成功终态: {job.status}", "COLLECT_NOT_SUCCESS", 422)
        result, error = _validate_collect_result(_extract_job_result(job), report_date)
        if result is None:
            raise WorkflowError(error, "COLLECT_RESULT_INVALID", 422)
        archive = result.get("archive") or {}
        md = _verify_artifact(db, archive.get("md"), "md", report_date)
        html = _verify_artifact(db, archive.get("html"), "html", report_date)
        output = {
            "verified": True,
            "report_date": report_date,
            "status": result["status"],
            "md": md["id"],
            "html": html["id"],
            "sha256": {"md": md["sha256"], "html": html["sha256"]},
            "size_bytes": {"md": md["size_bytes"], "html": html["size_bytes"]},
            "ok_count": result["ok_count"],
            "failed_count": result["failed_count"],
            "high_count": result["high_count"],
            "medium_count": result["medium_count"],
            "login_failures_total": result["login_failures_total"],
            "banned_ips_total": result["banned_ips_total"],
            "server_count": result["server_count"],
            "job_id": job_id,
            "verified_at": _iso(now),
        }
    except WorkflowError as exc:
        return _fail_step_and_run(db, step, worker_id, f"归档验收失败[{exc.code}]: {exc.message}", now)
    except Exception as exc:  # noqa: BLE001
        logger.exception("workflow accept verification error run=%s", run.id)
        return _fail_step_and_run(db, step, worker_id, f"归档验收异常: {exc}", now)
    return _complete_step_and_advance(db, step, worker_id, output, now)


def _find_accept_output(db, run_id: str) -> Dict[str, Any]:
    accept = (
        db.query(WorkflowStepRun)
        .filter(WorkflowStepRun.run_id == run_id, WorkflowStepRun.step_key == "accept")
        .first()
    )
    return dict(accept.output_json or {}) if accept is not None else {}


def _ensure_notify_outbox(db, run: WorkflowRun, now: datetime) -> Tuple[Optional[WorkflowOutbox], bool]:
    event_key = f"{run.id}:notify:1"
    row = db.query(WorkflowOutbox).filter(WorkflowOutbox.event_key == event_key).first()
    if row is not None:
        return row, False
    accept_output = _find_accept_output(db, run.id)
    payload = _build_notify_payload(run, accept_output)
    row = WorkflowOutbox(
        id=uuid.uuid4().hex,
        event_key=event_key,
        run_id=run.id,
        step_key="notify",
        destination=NOTIFY_DESTINATION,
        event_type=NOTIFY_EVENT_TYPE,
        payload_json=payload,
        status="PENDING",
        attempts=0,
        max_attempts=DEFAULT_OUTBOX_MAX_ATTEMPTS,
        next_attempt_at=now,
        lease_owner=None,
        lease_token_hash=None,
        lease_expires_at=None,
        created_at=now,
        updated_at=now,
    )
    db.add(row)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        row = db.query(WorkflowOutbox).filter(WorkflowOutbox.event_key == event_key).first()
        return row, False
    return row, True


def _process_notify_dispatch(
    db, run: WorkflowRun, step: WorkflowStepRun, worker_id: str, now: datetime
) -> bool:
    try:
        ob, _created = _ensure_notify_outbox(db, run, now)
    except Exception as exc:  # noqa: BLE001
        logger.exception("workflow notify create outbox failed run=%s", run.id)
        return _fail_step_and_run(db, step, worker_id, f"创建通知事件失败: {exc}", now)
    if ob is None:
        return _fail_step_and_run(db, step, worker_id, "创建通知事件失败", now)
    fencing = int(step.fencing_token or 0)
    ok = _fenced_step_update(
        db,
        step.id,
        fencing,
        worker_id,
        {
            "status": "WAITING_EXTERNAL",
            "external_kind": "outbox",
            "external_id": ob.id,
            "lease_owner": None,
            "lease_expires_at": None,
            "updated_at": now,
        },
    )
    if not ok:
        db.rollback()
        return False
    run = db.query(WorkflowRun).filter(WorkflowRun.id == run.id).first()
    run.status = "CANCELLING" if run.cancel_requested else "WAITING_EXTERNAL"
    run.current_step_key = step.step_key
    run.updated_at = now
    db.commit()
    return True


def _poll_notify(
    db, run: WorkflowRun, step: WorkflowStepRun, worker_id: str, now: datetime
) -> bool:
    ob = (
        db.query(WorkflowOutbox).filter(WorkflowOutbox.id == step.external_id).first()
        if step.external_id
        else None
    )
    if ob is None:
        return _fail_step_and_run(db, step, worker_id, "通知 outbox 记录不存在", now)
    if run.cancel_requested:
        if ob.status == "PENDING":
            res = db.execute(
                update(WorkflowOutbox)
                .where(WorkflowOutbox.id == ob.id, WorkflowOutbox.status == "PENDING")
                .values(status="CANCELLED", last_error="cancelled before delivery", updated_at=now)
                .execution_options(synchronize_session=False)
            )
            db.commit()
            if getattr(res, "rowcount", 0) == 1:
                return _finish_cancel_step(
                    db, step, worker_id, now, output={"outbox_id": ob.id, "outbox_status": "CANCELLED"}
                )
            return _release_step_lease(db, step, worker_id, now)
        if ob.status == "IN_FLIGHT":
            # A delivery lease is already held elsewhere; wait for the real
            # terminal acknowledgement/failure instead of revoking it.
            return _release_step_lease(db, step, worker_id, now)
        if ob.status == "DELIVERED":
            return _finish_cancel_step(
                db,
                step,
                worker_id,
                now,
                step_status="SUCCEEDED",
                output={
                    "outbox_id": ob.id,
                    "outbox_status": "DELIVERED",
                    "external_ref": ob.external_ref,
                    "confirmed_at": _iso(ob.confirmed_at),
                },
                extra={"delivered": True, "outbox_id": ob.id, "external_ref": ob.external_ref},
            )
        if ob.status == "FAILED":
            return _finish_cancel_step(
                db,
                step,
                worker_id,
                now,
                step_status="FAILED",
                error=ob.last_error or "notification delivery failed",
                extra={"delivered": False, "outbox_id": ob.id},
            )
        # CANCELLED or unknown
        return _finish_cancel_step(
            db, step, worker_id, now, output={"outbox_id": ob.id, "outbox_status": ob.status}
        )
    if ob.status == "DELIVERED":
        return _finalize_notify_success(db, run, step, worker_id, ob, now)
    if ob.status == "FAILED":
        error = ob.last_error or "notification delivery failed"
        ok = _fenced_step_update(
            db,
            step.id,
            int(step.fencing_token or 0),
            worker_id,
            {
                "status": "FAILED",
                "error": error[:4000],
                "finished_at": now,
                "lease_owner": None,
                "lease_expires_at": None,
                "updated_at": now,
            },
        )
        if not ok:
            db.rollback()
            return False
        run = db.query(WorkflowRun).filter(WorkflowRun.id == run.id).first()
        run.status = "PARTIAL"
        run.error = f"通知投递失败: {error}"[:4000]
        run.current_step_key = step.step_key
        run.finished_at = now
        run.updated_at = now
        run.result_json = {**(run.result_json or {}), "outbox_id": ob.id, "delivery": "failed"}
        db.commit()
        return True
    # PENDING / IN_FLIGHT: waiting for an external consumer.
    return _release_step_lease(db, step, worker_id, now)


def _finalize_notify_success(
    db, run: WorkflowRun, step: WorkflowStepRun, worker_id: str, ob: WorkflowOutbox, now: datetime
) -> bool:
    ok = _fenced_step_update(
        db,
        step.id,
        int(step.fencing_token or 0),
        worker_id,
        {
            "status": "SUCCEEDED",
            "output_json": {
                "outbox_id": ob.id,
                "outbox_status": "DELIVERED",
                "external_ref": ob.external_ref,
                "confirmed_at": _iso(ob.confirmed_at),
            },
            "finished_at": now,
            "lease_owner": None,
            "lease_expires_at": None,
            "updated_at": now,
            "error": None,
        },
    )
    if not ok:
        db.rollback()
        return False
    run = db.query(WorkflowRun).filter(WorkflowRun.id == run.id).first()
    cancellable = bool(run.cancel_requested) or run.status == "CANCELLING"
    if cancellable:
        run.cancel_requested = True
        run.status = "CANCELLED"
        run.result_json = {
            **(run.result_json or {}),
            "cancelled": True,
            "delivered": True,
            "outbox_id": ob.id,
            "external_ref": ob.external_ref,
        }
    else:
        run.status = "SUCCEEDED"
        run.result_json = {
            **(run.result_json or {}),
            "outbox_id": ob.id,
            "external_ref": ob.external_ref,
            "delivered": True,
        }
    run.current_step_key = step.step_key
    run.finished_at = now
    run.updated_at = now
    _cancel_downstream(db, run, now)
    db.commit()
    return True


# ---------------------------------------------------------------------------
# Cancellation tick
# ---------------------------------------------------------------------------

def _tick_cancel(
    db,
    run: WorkflowRun,
    step: WorkflowStepRun,
    *,
    worker_id: str,
    lease_seconds: int,
    now: datetime,
) -> bool:
    # Unexecuted steps can be cancelled directly without claiming.
    if step.status in ("PENDING", "RETRY_WAIT"):
        res = db.execute(
            update(WorkflowStepRun)
            .where(
                WorkflowStepRun.id == step.id,
                WorkflowStepRun.status.in_(["PENDING", "RETRY_WAIT"]),
            )
            .values(
                status="CANCELLED",
                finished_at=now,
                lease_owner=None,
                lease_expires_at=None,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        if getattr(res, "rowcount", 0) == 1:
            db.commit()
            db.expire_all()
            run = db.query(WorkflowRun).filter(WorkflowRun.id == run.id).first()
            _finalize_cancel(db, run, now, extra={"cancelled_step": step.step_key})
            return True
        db.rollback()
        return False

    if step.status not in ("RUNNING", "WAITING_EXTERNAL"):
        return False

    # Active lease held by another worker: wait for it to finish or expire.
    if step.lease_owner and step.lease_expires_at and step.lease_expires_at > now:
        return False

    if not _claim_step(db, step, worker_id=worker_id, lease_seconds=lease_seconds, now=now):
        return False
    db.expire_all()
    run = db.query(WorkflowRun).filter(WorkflowRun.id == run.id).first()
    step = db.query(WorkflowStepRun).filter(WorkflowStepRun.id == step.id).first()

    if step.step_type == "verify_archive":
        return _finish_cancel_step(
            db, step, worker_id, now, output={"cancelled_before_completion": True}
        )
    if step.step_type == "tool_job":
        job_id = step.external_id
        if not job_id:
            # Not dispatched yet: cancel inline, never create/start a job.
            return _finish_cancel_step(
                db, step, worker_id, now, output={"cancelled_before_dispatch": True}
            )
        job = db.query(OperationJob).filter(OperationJob.id == job_id).first()
        if job is None:
            return _finish_cancel_step(
                db, step, worker_id, now, output={"job_id": job_id, "job_status": "missing"}
            )
        if job.status in ("queued", "retrying"):
            # Cancel a job atomically only while no job worker has claimed it.
            res = db.execute(
                update(OperationJob)
                .where(OperationJob.id == job_id, OperationJob.status.in_(["queued", "retrying"]))
                .values(
                    status="cancelled",
                    progress=100,
                    error_message="cancelled by workflow",
                    finished_at=now,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            )
            db.commit()
            if getattr(res, "rowcount", 0) == 1:
                return _finish_cancel_step(
                    db,
                    step,
                    worker_id,
                    now,
                    output={"job_id": job_id, "job_status": "cancelled"},
                    extra={"job_id": job_id, "job_status": "cancelled"},
                )
            # Lost the race: job worker claimed it; wait for real terminal state.
            return _release_step_lease(db, step, worker_id, now)
        if job.status == "running":
            # In-flight external work is never revoked; wait for its real end.
            return _release_step_lease(db, step, worker_id, now)
        return _finish_cancel_step(
            db,
            step,
            worker_id,
            now,
            output={"job_id": job_id, "job_status": job.status},
            extra={"job_id": job_id, "job_status": job.status},
        )
    if step.step_type == "outbox":
        ob = (
            db.query(WorkflowOutbox).filter(WorkflowOutbox.id == step.external_id).first()
            if step.external_id
            else None
        )
        if ob is None:
            return _finish_cancel_step(
                db, step, worker_id, now, output={"cancelled_before_dispatch": True}
            )
        if ob.status == "PENDING":
            res = db.execute(
                update(WorkflowOutbox)
                .where(WorkflowOutbox.id == ob.id, WorkflowOutbox.status == "PENDING")
                .values(status="CANCELLED", last_error="cancelled before delivery", updated_at=now)
                .execution_options(synchronize_session=False)
            )
            db.commit()
            if getattr(res, "rowcount", 0) == 1:
                return _finish_cancel_step(
                    db,
                    step,
                    worker_id,
                    now,
                    output={"outbox_id": ob.id, "outbox_status": "CANCELLED"},
                    extra={"outbox_id": ob.id},
                )
            return _release_step_lease(db, step, worker_id, now)
        if ob.status == "IN_FLIGHT":
            return _release_step_lease(db, step, worker_id, now)
        if ob.status == "DELIVERED":
            return _finish_cancel_step(
                db,
                step,
                worker_id,
                now,
                step_status="SUCCEEDED",
                output={
                    "outbox_id": ob.id,
                    "outbox_status": "DELIVERED",
                    "external_ref": ob.external_ref,
                    "confirmed_at": _iso(ob.confirmed_at),
                },
                extra={"delivered": True, "outbox_id": ob.id, "external_ref": ob.external_ref},
            )
        return _finish_cancel_step(
            db,
            step,
            worker_id,
            now,
            step_status="FAILED" if ob.status == "FAILED" else "CANCELLED",
            error=ob.last_error if ob.status == "FAILED" else None,
            output={"outbox_id": ob.id, "outbox_status": ob.status},
        )
    return _finish_cancel_step(db, step, worker_id, now)


# ---------------------------------------------------------------------------
# Tick
# ---------------------------------------------------------------------------

def _tick_run(
    db,
    run_id: str,
    *,
    worker_id: str,
    lease_seconds: int,
    now: datetime,
) -> bool:
    run = db.query(WorkflowRun).filter(WorkflowRun.id == run_id).first()
    if run is None or run.status in TERMINAL_RUN_STATUSES:
        return False
    steps = (
        db.query(WorkflowStepRun)
        .filter(WorkflowStepRun.run_id == run_id)
        .order_by(WorkflowStepRun.step_order.asc())
        .all()
    )
    if not steps:
        run.status = "FAILED"
        run.error = "工作流没有步骤定义"
        run.finished_at = now
        run.updated_at = now
        db.commit()
        return False
    step = next((s for s in steps if s.step_key == run.current_step_key), None)
    if step is None:
        step = next((s for s in steps if s.status not in ("SUCCEEDED", "CANCELLED")), None)
    if step is None:
        if run.cancel_requested or run.status == "CANCELLING":
            _finalize_cancel(db, run, now)
        return False

    if run.cancel_requested or run.status == "CANCELLING":
        return _tick_cancel(db, run, step, worker_id=worker_id, lease_seconds=lease_seconds, now=now)

    if step.status not in ("PENDING", "RETRY_WAIT", "WAITING_EXTERNAL", "RUNNING"):
        return False
    if step.status in ("PENDING", "RETRY_WAIT"):
        if step.available_at and step.available_at > now:
            return False
    else:
        if step.lease_owner and step.lease_expires_at and step.lease_expires_at > now:
            return False

    if not _claim_step(db, step, worker_id=worker_id, lease_seconds=lease_seconds, now=now):
        return False
    db.expire_all()
    run = db.query(WorkflowRun).filter(WorkflowRun.id == run_id).first()
    step = db.query(WorkflowStepRun).filter(WorkflowStepRun.id == step.id).first()
    if run is None or step is None:
        return False
    if run.cancel_requested or run.status == "CANCELLING":
        # Cancellation raced with the claim; release and let the cancel path
        # handle it on the next pass.
        _release_step_lease(db, step, worker_id, now)
        return False
    if step.status == "RUNNING":
        if step.step_type == "tool_job":
            return _process_collect_dispatch(db, run, step, worker_id, now)
        if step.step_type == "verify_archive":
            return _process_accept(db, run, step, worker_id, now)
        if step.step_type == "outbox":
            return _process_notify_dispatch(db, run, step, worker_id, now)
        return _fail_step_and_run(db, step, worker_id, f"未知步骤类型: {step.step_type}", now)
    if step.status == "WAITING_EXTERNAL":
        if step.step_type == "tool_job":
            return _poll_collect(db, run, step, worker_id, now)
        if step.step_type == "outbox":
            return _poll_notify(db, run, step, worker_id, now)
        if step.step_type == "verify_archive":
            return _process_accept(db, run, step, worker_id, now)
    return _release_step_lease(db, step, worker_id, now)


def run_workflow_tick(
    db=None,
    *,
    worker_id: Optional[str] = None,
    lease_seconds: int = DEFAULT_RUN_LEASE_SECONDS,
    max_steps: int = 20,
    now: Optional[datetime] = None,
    run_limit: int = 100,
):
    """Advance eligible workflow runs/steps once.

    Returns a stats dict {worker_id, processed, claims, errors}.  Each
    claimed step is processed in its own short transaction.
    """
    own_db = db is None
    if own_db:
        from app.db.base import SessionLocal

        db = SessionLocal()
    now = _naive(now) or _utcnow()
    worker_id = worker_id or (
        f"wf-{socket.gethostname()}-{os.getpid()}-{threading.get_ident()}"
    )[:160]
    lease_seconds = max(5, int(lease_seconds or DEFAULT_RUN_LEASE_SECONDS))
    max_steps = max(1, int(max_steps or 20))
    stats: Dict[str, Any] = {
        "worker_id": worker_id,
        "processed": 0,
        "claims": 0,
        "errors": [],
    }
    try:
        try:
            _expire_outbox_leases(db, now)
        except Exception:  # noqa: BLE001
            db.rollback()
            logger.exception("workflow expire outbox leases failed")
        runs = (
            db.query(WorkflowRun)
            .filter(WorkflowRun.status.in_(list(ACTIVE_RUN_STATUSES)))
            .order_by(WorkflowRun.created_at.asc(), WorkflowRun.id.asc())
            .limit(max(1, min(int(run_limit or 100), 500)))
            .all()
        )
        run_ids = [r.id for r in runs]
        for run_id in run_ids:
            if stats["claims"] >= max_steps:
                break
            try:
                claimed = _tick_run(
                    db,
                    run_id,
                    worker_id=worker_id,
                    lease_seconds=lease_seconds,
                    now=now,
                )
                if claimed:
                    stats["claims"] += 1
                    stats["processed"] += 1
            except Exception as exc:  # noqa: BLE001
                db.rollback()
                logger.exception("workflow tick failed run=%s", run_id)
                stats["errors"].append({"run_id": run_id, "error": str(exc)})
        return stats
    finally:
        if own_db:
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass


# ---------------------------------------------------------------------------
# Cancellation request
# ---------------------------------------------------------------------------

def request_cancel(db, run_id: str, *, actor: str = "system", reason: str = "") -> Optional[WorkflowRun]:
    now = _utcnow()
    run = db.query(WorkflowRun).filter(WorkflowRun.id == run_id).first()
    if run is None:
        raise WorkflowError("工作流运行不存在", "RUN_NOT_FOUND", 404)
    if run.status in TERMINAL_RUN_STATUSES:
        return run
    if not run.cancel_requested:
        run.cancel_requested = True
        run.cancel_reason = (reason or "").strip()[:2000] or f"cancelled by {actor or 'system'}"
        run.status = "CANCELLING"
        run.updated_at = now
        db.commit()
        db.refresh(run)
    return run


# ---------------------------------------------------------------------------
# Outbox: claim / ack / fail
# ---------------------------------------------------------------------------

def _expire_outbox_leases(db, now: datetime) -> int:
    res = db.execute(
        update(WorkflowOutbox)
        .where(
            WorkflowOutbox.status == "IN_FLIGHT",
            WorkflowOutbox.lease_expires_at.is_not(None),
            WorkflowOutbox.lease_expires_at < now,
            WorkflowOutbox.attempts >= WorkflowOutbox.max_attempts,
        )
        .values(
            status="FAILED",
            last_error="投递租约过期且重试次数耗尽",
            lease_owner=None,
            lease_token_hash=None,
            lease_expires_at=None,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )
    db.commit()
    return getattr(res, "rowcount", 0) or 0


def claim_outbox(
    db,
    *,
    worker_id: str,
    destination: str = "",
    lease_seconds: int = DEFAULT_OUTBOX_LEASE_SECONDS,
    limit: int = 1,
    now: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """Atomically claim deliverable outbox events.

    Deliverable: PENDING and due (next_attempt_at null or <= now), or
    IN_FLIGHT whose lease expired and which still has remaining attempts.
    Each returned item contains the raw lease_token exactly once; only its
    SHA-256 digest is persisted.
    """
    now = _naive(now) or _utcnow()
    lease_seconds = max(5, int(lease_seconds or DEFAULT_OUTBOX_LEASE_SECONDS))
    limit = max(1, min(int(limit or 1), 100))
    worker_id = (worker_id or "outbox-worker")[:160]
    _expire_outbox_leases(db, now)
    query = db.query(WorkflowOutbox).filter(
        WorkflowOutbox.attempts < WorkflowOutbox.max_attempts,
        or_(
            (WorkflowOutbox.status == "PENDING")
            & (or_(WorkflowOutbox.next_attempt_at.is_(None), WorkflowOutbox.next_attempt_at <= now)),
            (WorkflowOutbox.status == "IN_FLIGHT")
            & (
                WorkflowOutbox.lease_expires_at.is_(None)
                | (WorkflowOutbox.lease_expires_at <= now)
            ),
        ),
    )
    if destination:
        query = query.filter(WorkflowOutbox.destination == destination)
    candidates = (
        query.order_by(WorkflowOutbox.created_at.asc(), WorkflowOutbox.id.asc())
        .limit(limit)
        .all()
    )
    claimed: List[Dict[str, Any]] = []
    for cand in candidates:
        raw_token = secrets.token_urlsafe(32)
        token_hash = _sha256_text(raw_token)
        lease_until = now + timedelta(seconds=lease_seconds)
        conditions = [
            WorkflowOutbox.id == cand.id,
            WorkflowOutbox.status == cand.status,
            WorkflowOutbox.attempts == int(cand.attempts or 0),
        ]
        if cand.status == "IN_FLIGHT":
            conditions.append(
                or_(
                    WorkflowOutbox.lease_expires_at.is_(None),
                    WorkflowOutbox.lease_expires_at <= now,
                )
            )
        res = db.execute(
            update(WorkflowOutbox)
            .where(*conditions)
            .values(
                status="IN_FLIGHT",
                attempts=int(cand.attempts or 0) + 1,
                lease_owner=worker_id,
                lease_token_hash=token_hash,
                lease_expires_at=lease_until,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        db.commit()
        if getattr(res, "rowcount", 0) != 1:
            continue
        row = db.query(WorkflowOutbox).filter(WorkflowOutbox.id == cand.id).first()
        if row is None:
            continue
        item = outbox_to_dict(row)
        item["lease_token"] = raw_token
        claimed.append(item)
    return claimed


def _validate_outbox_lease(row: Optional[WorkflowOutbox], lease_token: str, now: datetime) -> WorkflowOutbox:
    if row is None:
        raise WorkflowError("Outbox 事件不存在", "OUTBOX_NOT_FOUND", 404)
    if row.status == "DELIVERED":
        raise WorkflowError("Outbox 事件已确认，不能重复处理", "OUTBOX_ALREADY_DELIVERED", 409)
    if row.status != "IN_FLIGHT":
        raise WorkflowError(f"Outbox 状态不允许该操作: {row.status}", "OUTBOX_STATE_INVALID", 409)
    token = str(lease_token or "")
    stored = str(row.lease_token_hash or "")
    if not token or not stored or not hmac.compare_digest(_sha256_text(token), stored):
        raise WorkflowError("Outbox 租约 token 无效", "OUTBOX_LEASE_INVALID", 409)
    if row.lease_expires_at is None or row.lease_expires_at <= now:
        raise WorkflowError("Outbox 租约已过期", "OUTBOX_LEASE_EXPIRED", 409)
    return row


def ack_outbox(
    db,
    outbox_id: str,
    *,
    lease_token: str,
    external_ref: str = "",
    actor: str = "",
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    now = _naive(now) or _utcnow()
    row = db.query(WorkflowOutbox).filter(WorkflowOutbox.id == outbox_id).first()
    row = _validate_outbox_lease(row, lease_token, now)
    token_hash = _sha256_text(str(lease_token))
    res = db.execute(
        update(WorkflowOutbox)
        .where(
            WorkflowOutbox.id == row.id,
            WorkflowOutbox.status == "IN_FLIGHT",
            WorkflowOutbox.lease_token_hash == token_hash,
            WorkflowOutbox.lease_expires_at > now,
        )
        .values(
            status="DELIVERED",
            external_ref=(str(external_ref or "").strip()[:255] or None),
            confirmed_at=now,
            lease_owner=None,
            lease_token_hash=None,
            lease_expires_at=None,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )
    db.commit()
    if getattr(res, "rowcount", 0) != 1:
        db.expire_all()
        fresh = db.query(WorkflowOutbox).filter(WorkflowOutbox.id == outbox_id).first()
        _validate_outbox_lease(fresh, lease_token, now)
        raise WorkflowError("Outbox 确认失败（并发状态变化）", "OUTBOX_CONFLICT", 409)
    db.expire_all()
    fresh = db.query(WorkflowOutbox).filter(WorkflowOutbox.id == outbox_id).first()
    return outbox_to_dict(fresh)


def fail_outbox(
    db,
    outbox_id: str,
    *,
    lease_token: str,
    error: str,
    retryable: bool = True,
    now: Optional[datetime] = None,
    retry_base_seconds: int = DEFAULT_OUTBOX_RETRY_BASE_SECONDS,
    retry_max_seconds: int = DEFAULT_OUTBOX_RETRY_MAX_SECONDS,
) -> Dict[str, Any]:
    now = _naive(now) or _utcnow()
    row = db.query(WorkflowOutbox).filter(WorkflowOutbox.id == outbox_id).first()
    row = _validate_outbox_lease(row, lease_token, now)
    token_hash = _sha256_text(str(lease_token))
    attempts = int(row.attempts or 0)
    error_text = (str(error or "") or "delivery failed")[:4000]
    if not retryable or attempts >= int(row.max_attempts or 0):
        new_status = "FAILED"
        next_at = None
    else:
        new_status = "PENDING"
        delay = min(
            int(retry_max_seconds),
            int(retry_base_seconds) * (2 ** max(0, attempts - 1)),
        )
        next_at = now + timedelta(seconds=max(1, delay))
    res = db.execute(
        update(WorkflowOutbox)
        .where(
            WorkflowOutbox.id == row.id,
            WorkflowOutbox.status == "IN_FLIGHT",
            WorkflowOutbox.lease_token_hash == token_hash,
            WorkflowOutbox.lease_expires_at > now,
        )
        .values(
            status=new_status,
            next_attempt_at=next_at,
            last_error=error_text,
            lease_owner=None,
            lease_token_hash=None,
            lease_expires_at=None,
            updated_at=now,
            confirmed_at=None,
        )
        .execution_options(synchronize_session=False)
    )
    db.commit()
    if getattr(res, "rowcount", 0) != 1:
        db.expire_all()
        fresh = db.query(WorkflowOutbox).filter(WorkflowOutbox.id == outbox_id).first()
        _validate_outbox_lease(fresh, lease_token, now)
        raise WorkflowError("Outbox 失败上报冲突", "OUTBOX_CONFLICT", 409)
    db.expire_all()
    fresh = db.query(WorkflowOutbox).filter(WorkflowOutbox.id == outbox_id).first()
    return outbox_to_dict(fresh)


# ---------------------------------------------------------------------------
# Background worker
# ---------------------------------------------------------------------------

_WORKER_STATE: Dict[str, Any] = {"thread": None, "stop_event": None}


def workflow_worker_enabled() -> bool:
    raw = str(os.getenv("OPS_WORKFLOW_WORKER_ENABLED", "1")).strip().lower()
    return raw not in ("0", "false", "no", "off", "")


def workflow_worker_interval() -> float:
    try:
        value = float(os.getenv("OPS_WORKFLOW_WORKER_INTERVAL_SECONDS", "5") or 5)
    except (TypeError, ValueError):
        value = 5.0
    return max(0.2, min(value, 300.0))


def run_workflow_worker_forever(
    stop_event: Optional[threading.Event] = None,
    *,
    interval: Optional[float] = None,
    lease_seconds: int = DEFAULT_RUN_LEASE_SECONDS,
    max_steps: int = 20,
) -> None:
    stop_event = stop_event or threading.Event()
    sleep_seconds = float(interval if interval is not None else workflow_worker_interval())
    while not stop_event.is_set():
        try:
            run_workflow_tick(lease_seconds=lease_seconds, max_steps=max_steps)
        except Exception:  # noqa: BLE001
            logger.exception("workflow worker tick failed")
        stop_event.wait(sleep_seconds)


def start_workflow_worker(
    stop_event: Optional[threading.Event] = None,
    *,
    interval: Optional[float] = None,
) -> Optional[threading.Thread]:
    thread = _WORKER_STATE.get("thread")
    if thread is not None and thread.is_alive():
        return thread
    ev = stop_event or threading.Event()
    _WORKER_STATE["stop_event"] = ev
    thread = threading.Thread(
        target=run_workflow_worker_forever,
        kwargs={"stop_event": ev, "interval": interval},
        name="workflow-worker",
        daemon=True,
    )
    thread.start()
    _WORKER_STATE["thread"] = thread
    return thread


def stop_workflow_worker(timeout: float = 5.0) -> None:
    ev = _WORKER_STATE.get("stop_event")
    thread = _WORKER_STATE.get("thread")
    if ev is not None:
        ev.set()
    if thread is not None and thread.is_alive():
        thread.join(timeout=timeout)
    _WORKER_STATE["thread"] = None
    _WORKER_STATE["stop_event"] = None
