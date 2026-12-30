"""MCP/OpenClaw tools for the durable workflow engine.

All write-ish tools (start/cancel/claim/ack/fail) are explicit medium-risk
writes that require the standard CONFIRM <tool name> confirmation phrase and
an allow_write tool token; none of them masquerade as inspection_execute.
"""
from __future__ import annotations

from typing import Any, Dict

from fastapi import HTTPException

from app.services import workflow_engine as svc
from app.services.tool_registry import registry


def _actor(ctx) -> str:
    return (
        getattr(ctx, "username", "")
        or getattr(ctx, "token_owner", "")
        or getattr(ctx, "client_name", "")
        or "tool"
    )


def _raise_http(exc: svc.WorkflowError):
    raise HTTPException(
        status_code=exc.status_code,
        detail={"code": exc.code, "message": exc.message},
    )


@registry.register(
    name="ops.workflow.start_daily_vitals",
    title="启动每日综合巡检工作流",
    description=(
        "以持久化 Workflow 方式启动 daily-vitals 每日综合巡检：collect（统一任务中心执行 ops.inspection.run_daily_vitals）"
        "→ accept（核验 md/html 归档文件与 sha256）→ notify（写入 Outbox 待通知）。"
        "同一 report_date 重复触发幂等复用同一运行；手动补跑请传 rerun_of + reason。"
        "写工具，需带 confirm_text='CONFIRM ops.workflow.start_daily_vitals'。"
    ),
    scopes=["ops:read", "ops:write"],
    risk="medium",
    category="workflow",
    write=True,
    requires_confirmation=True,
    ai_callable=True,
    ai_auto_callable=False,
    input_schema={
        "type": "object",
        "properties": {
            "report_date": {"type": "string", "description": "报告日期 YYYY-MM-DD，缺省按 daily-vitals 计划时区的今天"},
            "idempotency_key": {"type": "string", "description": "可选幂等键（最长 255 字符）"},
            "rerun_of": {"type": "string", "description": "可选：补跑的原运行 ID"},
            "reason": {"type": "string", "description": "补跑原因（rerun_of 必填）"},
            "confirm_text": {"type": "string", "description": "确认短语：CONFIRM ops.workflow.start_daily_vitals"},
        },
        "additionalProperties": False,
    },
)
def start_daily_vitals(args: Dict[str, Any], ctx, db):
    args = args or {}
    try:
        run, created = svc.start_daily_vitals_run(
            db,
            report_date=args.get("report_date"),
            actor=_actor(ctx),
            trigger_type="tool",
            idempotency_key=args.get("idempotency_key"),
            rerun_of=args.get("rerun_of"),
            reason=args.get("reason"),
        )
    except svc.WorkflowError as exc:
        _raise_http(exc)
    return {
        "created": created,
        "run": svc.run_to_dict(run, db=db, include_steps=True),
    }


@registry.register(
    name="ops.workflow.get_run",
    title="查询工作流运行",
    description="查询单个 Workflow 运行的状态、步骤、外部任务/Outbox 关联与结果。只读。",
    scopes=["ops:read"],
    risk="low",
    category="workflow_read",
    write=False,
    ai_callable=True,
    ai_auto_callable=True,
    input_schema={
        "type": "object",
        "properties": {"run_id": {"type": "string", "description": "工作流运行 ID"}},
        "required": ["run_id"],
        "additionalProperties": False,
    },
)
def get_run(args: Dict[str, Any], ctx, db):
    run_id = str((args or {}).get("run_id") or "").strip()
    if not run_id:
        raise HTTPException(status_code=400, detail={"code": "RUN_ID_REQUIRED", "message": "run_id is required"})
    data = svc.get_workflow_run(db, run_id, include_steps=True)
    if data is None:
        raise HTTPException(status_code=404, detail={"code": "RUN_NOT_FOUND", "message": "工作流运行不存在"})
    return {"run": data}


@registry.register(
    name="ops.workflow.list_runs",
    title="列出工作流运行",
    description="按状态/工作流键分页列出 Workflow 运行记录。只读。",
    scopes=["ops:read"],
    risk="low",
    category="workflow_read",
    write=False,
    ai_callable=True,
    ai_auto_callable=True,
    input_schema={
        "type": "object",
        "properties": {
            "status": {"type": "string", "description": "可选状态过滤"},
            "workflow_key": {"type": "string", "description": "可选工作流键过滤"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            "offset": {"type": "integer", "minimum": 0, "default": 0},
        },
        "additionalProperties": False,
    },
)
def list_runs(args: Dict[str, Any], ctx, db):
    args = args or {}
    items = svc.list_workflow_runs(
        db,
        status=str(args.get("status") or ""),
        workflow_key=str(args.get("workflow_key") or ""),
        limit=int(args.get("limit") or 50),
        offset=int(args.get("offset") or 0),
    )
    return {"count": len(items), "items": items}


@registry.register(
    name="ops.workflow.cancel_run",
    title="取消工作流运行",
    description=(
        "协作式取消 Workflow 运行：未派发步骤与未发送通知被取消，已在执行的采集任务与已租约的 Outbox 不强制撤销，"
        "待其真实终态后运行记为 CANCELLED。写工具，需 confirm_text='CONFIRM ops.workflow.cancel_run'。"
    ),
    scopes=["ops:read", "ops:write"],
    risk="medium",
    category="workflow",
    write=True,
    requires_confirmation=True,
    ai_callable=True,
    ai_auto_callable=False,
    input_schema={
        "type": "object",
        "properties": {
            "run_id": {"type": "string", "description": "工作流运行 ID"},
            "reason": {"type": "string", "description": "取消原因"},
            "confirm_text": {"type": "string", "description": "确认短语：CONFIRM ops.workflow.cancel_run"},
        },
        "required": ["run_id"],
        "additionalProperties": False,
    },
)
def cancel_run(args: Dict[str, Any], ctx, db):
    args = args or {}
    run_id = str(args.get("run_id") or "").strip()
    if not run_id:
        raise HTTPException(status_code=400, detail={"code": "RUN_ID_REQUIRED", "message": "run_id is required"})
    try:
        run = svc.request_cancel(db, run_id, actor=_actor(ctx), reason=str(args.get("reason") or ""))
    except svc.WorkflowError as exc:
        _raise_http(exc)
    return {"run": svc.run_to_dict(run, db=db, include_steps=True)}


@registry.register(
    name="ops.workflow.claim_outbox",
    title="领取待发送的 Workflow 通知",
    description=(
        "原子领取指定 destination 的 PENDING（到期）或租约过期的 IN_FLIGHT Outbox 事件，返回事件与一次性 lease_token（明文仅返回一次，DB 仅存 sha256）。"
        "写工具，需 confirm_text='CONFIRM ops.workflow.claim_outbox'。"
    ),
    scopes=["ops:read", "ops:write"],
    risk="medium",
    category="workflow_outbox",
    write=True,
    requires_confirmation=True,
    ai_callable=True,
    ai_auto_callable=False,
    input_schema={
        "type": "object",
        "properties": {
            "destination": {"type": "string", "description": "可选目的地过滤，如 openclaw_matrix"},
            "lease_seconds": {"type": "integer", "minimum": 5, "maximum": 3600, "default": 300},
            "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 1},
            "confirm_text": {"type": "string", "description": "确认短语：CONFIRM ops.workflow.claim_outbox"},
        },
        "additionalProperties": False,
    },
)
def claim_outbox_tool(args: Dict[str, Any], ctx, db):
    args = args or {}
    worker_id = f"{_actor(ctx)}:{getattr(ctx, 'token_id', '') or 'session'}"[:160]
    items = svc.claim_outbox(
        db,
        worker_id=worker_id,
        destination=str(args.get("destination") or ""),
        lease_seconds=int(args.get("lease_seconds") or svc.DEFAULT_OUTBOX_LEASE_SECONDS),
        limit=int(args.get("limit") or 1),
    )
    return {"count": len(items), "items": items}


@registry.register(
    name="ops.workflow.ack_outbox",
    title="确认 Workflow 通知已送达",
    description=(
        "使用 claim 返回的 lease_token 确认 Outbox 事件已送达，写入 external_ref 并置为 DELIVERED。"
        "token 错误、过期或重复确认都会被拒绝。写工具，需 confirm_text='CONFIRM ops.workflow.ack_outbox'。"
    ),
    scopes=["ops:read", "ops:write"],
    risk="medium",
    category="workflow_outbox",
    write=True,
    requires_confirmation=True,
    ai_callable=True,
    ai_auto_callable=False,
    input_schema={
        "type": "object",
        "properties": {
            "outbox_id": {"type": "string", "description": "Outbox 事件 ID"},
            "lease_token": {"type": "string", "description": "领取时一次性返回的租约 token"},
            "external_ref": {"type": "string", "description": "外部消息引用（如 Matrix event_id）"},
            "confirm_text": {"type": "string", "description": "确认短语：CONFIRM ops.workflow.ack_outbox"},
        },
        "required": ["outbox_id", "lease_token"],
        "additionalProperties": False,
    },
)
def ack_outbox_tool(args: Dict[str, Any], ctx, db):
    args = args or {}
    try:
        item = svc.ack_outbox(
            db,
            str(args.get("outbox_id") or ""),
            lease_token=str(args.get("lease_token") or ""),
            external_ref=str(args.get("external_ref") or ""),
            actor=_actor(ctx),
        )
    except svc.WorkflowError as exc:
        _raise_http(exc)
    return {"outbox": item}


@registry.register(
    name="ops.workflow.fail_outbox",
    title="上报 Workflow 通知投递失败",
    description=(
        "使用 claim 返回的 lease_token 上报投递失败。retryable=true 且未超过最大次数时按退避回到 PENDING，"
        "否则置为 FAILED（运行记为 PARTIAL）。写工具，需 confirm_text='CONFIRM ops.workflow.fail_outbox'。"
    ),
    scopes=["ops:read", "ops:write"],
    risk="medium",
    category="workflow_outbox",
    write=True,
    requires_confirmation=True,
    ai_callable=True,
    ai_auto_callable=False,
    input_schema={
        "type": "object",
        "properties": {
            "outbox_id": {"type": "string", "description": "Outbox 事件 ID"},
            "lease_token": {"type": "string", "description": "领取时一次性返回的租约 token"},
            "error": {"type": "string", "description": "失败原因"},
            "retryable": {"type": "boolean", "default": True, "description": "是否允许重试"},
            "confirm_text": {"type": "string", "description": "确认短语：CONFIRM ops.workflow.fail_outbox"},
        },
        "required": ["outbox_id", "lease_token"],
        "additionalProperties": False,
    },
)
def fail_outbox_tool(args: Dict[str, Any], ctx, db):
    args = args or {}
    try:
        item = svc.fail_outbox(
            db,
            str(args.get("outbox_id") or ""),
            lease_token=str(args.get("lease_token") or ""),
            error=str(args.get("error") or ""),
            retryable=bool(args.get("retryable", True)),
        )
    except svc.WorkflowError as exc:
        _raise_http(exc)
    return {"outbox": item}
