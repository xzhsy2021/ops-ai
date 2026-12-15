"""执行计划后台执行 worker（ops.approval.execute_plan 异步化）。

execute_plan 消费确认短语后只负责入队并立即回执，真正的步骤执行放到这里的
后台守护线程：独立 SessionLocal、复用入队时创建的 OperationJob、结束后把
完整结果载荷（与同步返回同构）写进 job.result_json，由 ops.get_job_status 读取。

线程内不做任何审批/消费动作——确认短语在 execute_plan 里已经一次性消费，
这里只执行已 APPROVED 的计划。
"""
from __future__ import annotations

import logging
import threading
from typing import Any, Callable

from app.db.base import SessionLocal
from app.db.models import ExecutionPlan, OperationJob
from app.services.plan_executor import PlanExecutor, _utcnow

logger = logging.getLogger(__name__)

_TERMINAL_PLAN_STATUSES = ("SUCCEEDED", "FAILED", "PARTIAL_FAILED", "REJECTED", "EXPIRED")

ResultBuilder = Callable[[ExecutionPlan], dict[str, Any]]


def start_plan_execution(
    plan_id: str,
    job_id: str,
    result_builder: ResultBuilder | None = None,
) -> threading.Thread:
    """启动后台执行线程。start() 失败时抛出异常，由调用方收尾 job 与计划。"""
    thread = threading.Thread(
        target=_run,
        args=(plan_id, job_id, result_builder),
        name=f"ops-plan-exec-{str(plan_id)[:8]}",
        daemon=True,
    )
    thread.start()
    return thread


def _run(plan_id: str, job_id: str, result_builder: ResultBuilder | None) -> None:
    db = SessionLocal()
    try:
        PlanExecutor(db).execute(plan_id, job_id=job_id, result_builder=result_builder)
        _finalize(db, plan_id, job_id, result_builder)
    except Exception as exc:  # 执行器之外的兜底：不能让 job 永远停在 queued/running
        logger.exception("后台执行计划 %s 失败", plan_id)
        _mark_failed(db, plan_id, job_id, str(exc), result_builder)
    finally:
        try:
            db.close()
        except Exception:
            pass


def _finalize(
    db, plan_id: str, job_id: str, result_builder: ResultBuilder | None
) -> None:
    """执行器返回后补齐 job 收尾（执行器早退 / 被替换时由这里兜底）。"""
    job = db.query(OperationJob).filter(OperationJob.id == job_id).first()
    if job is None:
        return
    if job.status in ("success", "failed") and job.finished_at is not None:
        return  # 执行器已收尾

    plan = db.query(ExecutionPlan).filter(ExecutionPlan.id == plan_id).first()
    if plan is None:
        _close_job(db, job, "failed", {"error": "执行计划不存在", "plan_id": plan_id}, "执行计划不存在")
        return
    if plan.status == "PENDING_APPROVAL":
        _close_job(
            db, job, "failed",
            {"error": "计划未处于可执行状态（PENDING_APPROVAL）", "plan_id": plan_id},
            "计划未处于可执行状态（PENDING_APPROVAL）",
        )
        return
    if plan.status not in _TERMINAL_PLAN_STATUSES:
        message = f"执行器返回时计划仍处于非终态 {plan.status}，未产生执行结果"
        logger.error("计划 %s %s", plan_id, message)
        _close_job(db, job, "failed", {"error": message, "plan_id": plan_id, "status": plan.status}, message)
        return

    payload = _build_payload(plan, result_builder)
    status = "success" if plan.status == "SUCCEEDED" else "failed"
    _close_job(db, job, status, payload, plan.failure_reason if status == "failed" else None)


def _mark_failed(
    db, plan_id: str, job_id: str, message: str, result_builder: ResultBuilder | None
) -> None:
    try:
        job = db.query(OperationJob).filter(OperationJob.id == job_id).first()
        plan = db.query(ExecutionPlan).filter(ExecutionPlan.id == plan_id).first()
        if plan is not None and plan.status not in _TERMINAL_PLAN_STATUSES:
            plan.status = "FAILED"
            plan.failure_reason = message
        payload = _build_payload(plan, result_builder) if plan is not None else {
            "error": message,
            "plan_id": plan_id,
        }
        if job is not None:
            _close_job(db, job, "failed", payload, message)
        else:
            db.commit()
    except Exception:
        logger.exception("收尾失败的计划 %s / job %s 时出错", plan_id, job_id)
        try:
            db.rollback()
        except Exception:
            pass


def _build_payload(plan: ExecutionPlan, result_builder: ResultBuilder | None) -> dict[str, Any]:
    if result_builder is not None:
        try:
            payload = result_builder(plan)
            if isinstance(payload, dict):
                return payload
        except Exception:
            logger.exception("构建计划 %s 结果载荷失败，回退为摘要结构", plan.id)
    return {
        "plan_status": plan.status,
        "steps": [{"step_key": s.step_key, "status": s.status} for s in plan.steps],
    }


def _close_job(db, job: OperationJob, status: str, payload: dict[str, Any], error_message: str | None) -> None:
    job.status = status
    job.progress = 100
    job.result_json = payload
    if error_message:
        job.error_message = error_message
    job.finished_at = _utcnow()
    db.commit()
