"""ops.approval.execute_plan 异步化契约测试。

覆盖：默认 async 入队即回执、后台执行复用同一个 OperationJob、
sync 兼容模式与超时、非法 mode 不消费、线程启动失败与步骤失败的后台收尾。
"""
import threading
import time
import uuid
from unittest.mock import patch

import pytest

from app.db.base import Base, SessionLocal, engine
from app.db.migrations.runner import run_schema_migrations
from app.db.models import ExecutionPlan, OperationJob
from app.services.message_context import MessageContext
from app.services.qclaw_routing import compute_routing_revision, issue_ticket
from app.services.tool_context import ToolContext
from app.services.tool_registry import register_builtin_tools

_RUN_ID = uuid.uuid4().hex[:8]

register_builtin_tools()


def _payment_system():
    return {
        "payment": {
            "name": "payment",
            "message_routing": {
                "enabled": True,
                "aliases": ["支付"],
                "keywords": [],
                "priority": 10,
                "approvers": ["@alice:matrix.org"],
            },
            "services": [],
        }
    }


@pytest.fixture(autouse=True)
def _payment_system_config(monkeypatch):
    monkeypatch.setattr(
        "app.services.tool_adapters.approval_tools.get_all_systems",
        lambda: _payment_system(),
    )


@pytest.fixture(autouse=True)
def _strong_signing_key(monkeypatch):
    monkeypatch.setattr(
        "app.services.qclaw_routing.QCLAW_APPROVAL_SIGNING_KEY",
        "execute-plan-async-test-key-0123456789",
    )


@pytest.fixture(autouse=True)
def _default_mode_env(monkeypatch):
    monkeypatch.delenv("OPS_EXECUTE_PLAN_DEFAULT_MODE", raising=False)
    monkeypatch.delenv("OPS_EXECUTE_PLAN_SYNC_TIMEOUT_SECONDS", raising=False)


def _room(suffix: str) -> str:
    return f"!room-{_RUN_ID}-{suffix}:matrix.org"


def _event(suffix: str) -> str:
    return f"$evt-{_RUN_ID}-{suffix}:matrix.org"


def _steps() -> list[dict]:
    return [
        {
            "step_key": "restart",
            "action_type": "SERVICE_CONTROL",
            "parameters": {"control_action": "restart", "targets": ["s1"]},
            "dependencies": [],
        },
        {
            "step_key": "health",
            "action_type": "HEALTH_CHECK",
            "parameters": {"targets": ["s1"]},
            "dependencies": ["restart"],
        },
    ]


def _ctx(approver_matrix_ids=None):
    from app.services.tool_token import (
        resolve_approver_identities,
        resolve_channel_bindings,
    )

    return ToolContext(
        auth_type="tool_token",
        token_name="test-token",
        token_owner="test",
        allow_write=True,
        channel_bindings=resolve_channel_bindings(legacy=[]),
        approver_identities=resolve_approver_identities(
            legacy=approver_matrix_ids or ["@alice:matrix.org"]
        ),
    )


@pytest.fixture(scope="module")
def db():
    Base.metadata.create_all(engine)
    run_schema_migrations(engine)
    session = SessionLocal()
    yield session
    session.rollback()
    session.close()


def _prepare_args(suffix, **overrides):
    from app.services.tool_adapters.approval_tools import _routing_systems

    context = MessageContext(
        channel="matrix",
        channel_account_id="default",
        conversation_id=_room(suffix),
        message_id=_event(suffix),
        sender_id="@requester:matrix.org",
        content_sha256="a" * 64,
    )
    ticket = issue_ticket(
        context,
        "payment",
        "api",
        compute_routing_revision(_routing_systems()),
    )
    defaults = dict(
        message_context=context.to_dict(),
        routing_ticket=ticket.ticket,
        system_name="payment",
        service_name="api",
        environment="test",
        targets=["s1"],
        steps=_steps(),
        policy={"continue_on_error": False, "max_retries": 0},
        risk_level="high",
        ai_reason="test",
    )
    defaults.update(overrides)
    return defaults


def _prepare(db, suffix):
    from app.services.tool_adapters.approval_tools import approval_prepare_plan

    ctx = _ctx()
    return ctx, approval_prepare_plan(_prepare_args(suffix), ctx=ctx, db=db)


def _execute_args(prepared, suffix, **overrides):
    args = {
        "plan_id": prepared["plan_id"],
        "short_code": prepared["short_code"],
        "approver_matrix_id": "@alice:matrix.org",
        "room_id": _room(suffix),
        "approval_event_id": _event(f"approve-{suffix}"),
    }
    args.update(overrides)
    return args


def _job_snapshot(job_id):
    session = SessionLocal()
    try:
        job = session.query(OperationJob).filter(OperationJob.id == job_id).first()
        if job is None:
            return None
        return {
            "id": job.id,
            "status": job.status,
            "progress": job.progress,
            "result": job.result_json,
            "error_message": job.error_message,
            "finished_at": job.finished_at,
            "source_tool": job.source_tool,
            "title": job.title,
        }
    finally:
        session.close()


def _plan_snapshot(plan_id):
    session = SessionLocal()
    try:
        plan = session.query(ExecutionPlan).filter(ExecutionPlan.id == plan_id).first()
        if plan is None:
            return None
        return {
            "status": plan.status,
            "execution_job_id": plan.execution_job_id,
            "failure_reason": plan.failure_reason,
            "steps": [(s.step_key, s.status) for s in plan.steps],
        }
    finally:
        session.close()


def _wait_terminal(job_id, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snap = _job_snapshot(job_id)
        if snap and snap["status"] in ("success", "failed"):
            return snap
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} 未在 {timeout}s 内进入终态")


def _count_plan_jobs(plan_id):
    session = SessionLocal()
    try:
        return session.query(OperationJob).filter(
            OperationJob.title == f"执行计划: {plan_id}"
        ).count()
    finally:
        session.close()


def _blocking_handlers(gate: threading.Event):
    def _blocked(plan, step, db):
        if not gate.wait(timeout=20):
            raise RuntimeError("gate 未释放")
        return {"ok": True, "step": step.step_key}

    return {
        "SERVICE_CONTROL": _blocked,
        "HEALTH_CHECK": _blocked,
    }


def _ok_handlers():
    def _ok(plan, step, db):
        return {"ok": True, "step": step.step_key}

    return {"SERVICE_CONTROL": _ok, "HEALTH_CHECK": _ok}


def _failing_handlers():
    def _boom(plan, step, db):
        raise RuntimeError("boom")

    return {"SERVICE_CONTROL": _boom, "HEALTH_CHECK": _boom}


# ── 默认异步 ──

def test_default_async_returns_accepted_while_steps_still_blocked(db):
    """默认 async：步骤仍阻塞时立即返回受理回执，后台复用同一个 job 跑到终态。"""
    from app.services.tool_adapters.approval_tools import approval_execute_plan
    from app.services.plan_executor import STEP_HANDLERS

    suffix = "async-default"
    ctx, prepared = _prepare(db, suffix)
    gate = threading.Event()

    with patch.dict(STEP_HANDLERS, _blocking_handlers(gate)):
        started = time.monotonic()
        result = approval_execute_plan(_execute_args(prepared, suffix), ctx=ctx, db=db)
        elapsed = time.monotonic() - started

        assert elapsed < 5, f"async 模式不应等待步骤完成（耗时 {elapsed:.2f}s）"
        assert result["ok"] is True
        assert result["accepted"] is True
        assert result["completed"] is False
        assert result["mode"] == "async"
        assert result["status"] == "APPROVED"
        assert result["job_id"]
        assert result["job_status"] in ("queued", "running")
        assert "受理" in result["reply_template"]
        assert "唯一回报" in result["next_step"]
        assert "wait_job" in result["next_step"]

        gate.set()
        job = _wait_terminal(result["job_id"])

    assert job["status"] == "success"
    assert job["progress"] == 100
    assert job["finished_at"] is not None
    assert job["source_tool"] == "ops.approval.execute_plan"
    assert job["result"]["status"] == "SUCCEEDED"
    assert job["result"]["completed"] is True
    assert "执行成功完成" in job["result"]["reply_template"]
    assert "唯一回报" in job["result"]["next_step"]
    assert [s["step_key"] for s in job["result"]["steps"]] == ["restart", "health"]

    plan = _plan_snapshot(prepared["plan_id"])
    assert plan["status"] == "SUCCEEDED"
    assert plan["execution_job_id"] == result["job_id"]
    assert _count_plan_jobs(prepared["plan_id"]) == 1, "异步执行不得新建第二个 job"


def test_async_step_failure_marks_job_failed_with_full_result(db):
    """async：步骤失败时 job 置 failed，job.result 仍带完整回执与 next_step。"""
    from app.services.tool_adapters.approval_tools import approval_execute_plan
    from app.services.plan_executor import STEP_HANDLERS

    suffix = "async-failed"
    ctx, prepared = _prepare(db, suffix)

    with patch.dict(STEP_HANDLERS, _failing_handlers()):
        result = approval_execute_plan(_execute_args(prepared, suffix), ctx=ctx, db=db)
        job = _wait_terminal(result["job_id"])

    assert job["status"] == "failed"
    assert job["progress"] == 100
    assert "boom" in (job["error_message"] or "")
    assert job["result"]["status"] == "FAILED"
    assert job["result"]["ok"] is False
    assert "save_lesson" in job["result"]["next_step"]
    assert _plan_snapshot(prepared["plan_id"])["status"] == "FAILED"


def test_invalid_mode_rejected_without_consuming_plan(db):
    """非法 mode：直接报错，计划保持 PENDING_APPROVAL，不创建 job。"""
    from app.services.tool_adapters.approval_tools import approval_execute_plan

    suffix = "invalid-mode"
    ctx, prepared = _prepare(db, suffix)

    result = approval_execute_plan(
        _execute_args(prepared, suffix, mode="bogus"), ctx=ctx, db=db
    )

    assert result["ok"] is False
    assert result["error_code"] == "invalid_mode"
    assert _plan_snapshot(prepared["plan_id"])["status"] == "PENDING_APPROVAL"
    assert _count_plan_jobs(prepared["plan_id"]) == 0


def test_thread_start_failure_marks_job_and_plan_failed(db):
    """后台线程起不来：job 与计划都置失败，不留永远 queued 的 job。"""
    from app.services.tool_adapters.approval_tools import approval_execute_plan

    suffix = "thread-fail"
    ctx, prepared = _prepare(db, suffix)

    with patch.object(threading.Thread, "start", side_effect=RuntimeError("no threads")):
        result = approval_execute_plan(_execute_args(prepared, suffix), ctx=ctx, db=db)

    assert result["ok"] is False
    assert result["error_code"] == "execution_start_failed"
    assert result["job_id"]
    job = _job_snapshot(result["job_id"])
    assert job["status"] == "failed"
    assert job["progress"] == 100
    assert _plan_snapshot(prepared["plan_id"])["status"] == "FAILED"



# ── sync 兼容 ──

def test_sync_mode_returns_full_result_after_completion(db):
    """mode=sync：等待后台完成后返回与旧版同构的完整结果。"""
    from app.services.tool_adapters.approval_tools import approval_execute_plan
    from app.services.plan_executor import STEP_HANDLERS

    suffix = "sync-ok"
    ctx, prepared = _prepare(db, suffix)

    with patch.dict(STEP_HANDLERS, _ok_handlers()):
        result = approval_execute_plan(
            _execute_args(prepared, suffix, mode="sync"), ctx=ctx, db=db
        )

    assert result["ok"] is True
    assert result["completed"] is True
    assert result["accepted"] is False
    assert result["mode"] == "sync"
    assert result["status"] == "SUCCEEDED"
    assert result["job_id"]
    assert [s["status"] for s in result["steps"]] == ["SUCCEEDED", "SUCCEEDED"]
    assert "执行成功完成" in result["reply_template"]
    assert _count_plan_jobs(prepared["plan_id"]) == 1


def test_sync_mode_timeout_returns_accepted_and_keeps_running(db):
    """mode=sync 超时：返回受理回执，后台继续执行到终态。"""
    from app.services.tool_adapters.approval_tools import approval_execute_plan
    from app.services.plan_executor import STEP_HANDLERS

    suffix = "sync-timeout"
    ctx, prepared = _prepare(db, suffix)
    gate = threading.Event()

    with patch.dict(STEP_HANDLERS, _blocking_handlers(gate)):
        started = time.monotonic()
        result = approval_execute_plan(
            _execute_args(prepared, suffix, mode="sync", timeout_seconds=1),
            ctx=ctx,
            db=db,
        )
        elapsed = time.monotonic() - started

        assert result["accepted"] is True
        assert result["completed"] is False
        assert result["timed_out"] is True
        assert result["mode"] == "sync"
        assert elapsed < 10, f"超时后应立即返回（耗时 {elapsed:.2f}s）"

        gate.set()
        job = _wait_terminal(result["job_id"])

    assert job["status"] == "success"
    assert job["result"]["status"] == "SUCCEEDED"


def test_default_mode_env_override_switches_to_sync(db, monkeypatch):
    """OPS_EXECUTE_PLAN_DEFAULT_MODE=sync 时省略 mode 也走同步（应急回滚开关）。"""
    from app.services.tool_adapters.approval_tools import approval_execute_plan
    from app.services.plan_executor import STEP_HANDLERS

    monkeypatch.setenv("OPS_EXECUTE_PLAN_DEFAULT_MODE", "sync")
    suffix = "env-sync"
    ctx, prepared = _prepare(db, suffix)

    with patch.dict(STEP_HANDLERS, _ok_handlers()):
        result = approval_execute_plan(_execute_args(prepared, suffix), ctx=ctx, db=db)

    assert result["mode"] == "sync"
    assert result["completed"] is True
    assert result["status"] == "SUCCEEDED"


def test_execute_plan_schema_exposes_mode_and_timeout(db):
    """schema 暴露 mode / timeout_seconds，并说明默认异步。"""
    from app.services.tool_registry import registry

    tool = registry.get("ops.approval.execute_plan")
    props = tool.input_schema["properties"]
    assert props["mode"]["enum"] == ["async", "sync"]
    assert props["mode"]["default"] == "async"
    assert "timeout_seconds" in props
    assert "异步" in tool.description

