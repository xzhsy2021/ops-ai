"""Sequential execution of approved execution plans.

审批通过后，PlanExecutor 按冻结的步骤清单顺序执行步骤。每个步骤通过
类型注册表（STEP_HANDLERS）分发到对应业务执行器。所有 handler 接收
(plan, step, db) 三元组，返回可序列化结果。

设计要点：
- 步骤状态独立记录：PENDING -> RUNNING -> SUCCEEDED / FAILED / SKIPPED。
- 依赖前置步骤失败时，依赖步骤标记为 SKIPPED。
- continue_on_error=False 时，首个失败即停止，计划 FAILED。
- 已 SUCCEEDED 的步骤在恢复执行时不会重复执行。
- 计划处于 RUNNING 且存在 RUNNING 步骤（崩溃残留）时，无法证明安全恢复，
  标记计划 FAILED 并要求创建新计划，而不是猜测。
- handler 复用现有业务层实现，不调用旧的 prepare_* 审批工具（避免审批递归）。
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Callable

from sqlalchemy.orm import Session

from app.db.models import ExecutionPlan, ExecutionPlanStep, OperationJob

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# 步骤类型注册表：action_type -> handler(plan, step, db) -> dict
StepHandler = Callable[[ExecutionPlan, ExecutionPlanStep, Session], dict[str, Any]]


def _pick_step_param(params: dict, key: str, *aliases: str):
    """步骤参数两级读取：顶层 → action_parameters（2026-09-01）。

    agent 常按其他步骤惯例把业务参数嵌在 action_parameters 里（实测
    plan fab55b7a：system_name/service_name 嵌套导致执行失败）。
    """
    if not isinstance(params, dict):
        return None
    action_parameters = params.get("action_parameters")
    if not isinstance(action_parameters, dict):
        action_parameters = {}
    for source in (params, action_parameters):
        value = source.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        for alias in aliases:
            if value is None or (isinstance(value, str) and not value.strip()):
                value = source.get(alias)
        if value is not None and not (isinstance(value, str) and not value.strip()):
            return value
    return None


def _step_targets(plan: ExecutionPlan, params: dict) -> list[str]:
    """步骤目标服务器：顶层 → action_parameters → 计划级 targets。

    2026-11-16 事故（plan e4a46a04d9e0…）：agent 把 FILE_UPLOAD 的 targets 只写在
    MATRIX_PULL 惯用的 action_parameters 里，而旧实现对这些 handler 只做
    `params.get("targets")` 裸读 → 计划级 targets 又为空 → 执行到一半直接抛
    「文件上传操作需要至少一个目标服务器」，前序拉取已成功、后续步骤全废。
    SERVICE_CONTROL 早已走 `_pick_step_param` 两级读取，这里把同类步骤对齐。
    """
    value = _pick_step_param(params, "targets")
    if value is None or (isinstance(value, str) and not value.strip()):
        value = plan.targets or []
    if isinstance(value, str):
        value = [value]
    return [str(item) for item in (value or []) if str(item or "").strip()]



def _infer_service_from_steps(plan: ExecutionPlan, steps, db: Session) -> str:
    """系统级计划（service_name=None）按包名/文件名前缀匹配系统服务。

    例：包 crypto-trader-web.tar.gz → 服务 crypto-trader-web。推断只在
    OPS 配置（services 表）内匹配——配置里不存在则返回空（宁可失败也不
    臆测）。前提：MATRIX_PULL/FILE_UPLOAD 的 filename/package_name 常与
    服务同名（frontend 构建产物命名惯例）。
    """
    try:
        from app.db.models import Service

        candidates = set()
        for step in steps:
            params = getattr(step, "parameters", None) or {}
            for key in ("filename", "package_name"):
                value = _pick_step_param(params, key)
                if value:
                    candidates.add(str(value))
        if not candidates:
            return ""
        names = {
            s.name
            for s in db.query(Service).filter(Service.system_name == plan.system_name).all()
        }
        for raw in sorted(candidates):
            stem = str(raw)
            for suffix in (".tar.gz", ".tgz", ".zip", ".tar", ".gz"):
                if stem.endswith(suffix):
                    stem = stem[: -len(suffix)]
                    break
            if stem in names:
                return stem
            # 包名带系统前缀：crypto-trader-web → 也可能匹配全名服务
            for name in names:
                if stem == name or stem.startswith(name):
                    return name
        return ""
    except Exception:
        return ""


def _service_control_handler(plan: ExecutionPlan, step: ExecutionPlanStep, db: Session) -> dict[str, Any]:
    """服务控制（重启/停止/启动/更新）。复用 approval_executor 的 SSH 执行逻辑。"""
    from app.services.approval_executor import (
        ApprovalExecutor,
        MultiTargetExecutionError,
        describe_target_failures,
    )

    params = step.parameters or {}
    control_action = _pick_step_param(params, "control_action") or "restart"
    system_name = _pick_step_param(params, "system_name", "system") or plan.system_name
    service_name = _pick_step_param(params, "service_name", "service") or plan.service_name
    if not service_name:
        # 系统级计划（resolve 未命中服务级路由）时按包名前缀推断服务，
        # 推断仅在 OPS 配置内的服务名中匹配（不臆测）
        service_name = _infer_service_from_steps(plan, plan.steps, db)
    targets = _step_targets(plan, params)
    compose_service = _pick_step_param(params, "compose_service") or ""
    env = _pick_step_param(params, "env")
    compose_args = _pick_step_param(params, "compose_args")
    # 环境决定读哪套目录/脚本（crypto-trader 的 test-real 有独立路径）；
    # 步骤未显式指定时用计划的 environment，两者都没有则沿用旧的顶层配置。
    environment = str(_pick_step_param(params, "environment") or plan.environment or "").strip()

    if not targets:
        raise ValueError("服务控制步骤需要指定目标服务器列表")
    if not system_name or not service_name:
        raise ValueError(
            f"服务控制步骤需要 system_name 和 service_name（plan system={plan.system_name}, "
            f"service={plan.service_name}, 推断={service_name or '无'}）"
        )

    # 蓝绿更新走专用六段式执行器（dovo 2026-09-03 设计）：
    # 探测→上传→binupdate→pm2/日志验证→portupdate 切换→复验+失败自动回滚
    if control_action == "bg-update":
        return _bg_update_handler(plan, step, db, system_name, service_name, targets)

    executor = ApprovalExecutor(db)
    results = []
    for server_name in targets:
        try:
            result = executor._control_single_server(
                server_name, system_name, service_name, control_action,
                _approver_ctx(plan), compose_service=compose_service,
                env=env, compose_args=compose_args, environment=environment,
            )
            results.append(result)
        except Exception as e:
            results.append({"server": server_name, "ok": False, "error": str(e)})

    success_count = sum(1 for r in results if r.get("ok"))
    detail = {
        "action": "SERVICE_CONTROL",
        "control_action": control_action,
        "system": system_name,
        "service": service_name,
        "environment": environment,
        "targets": targets,
        "results": results,
        "success_count": success_count,
        "fail_count": len(results) - success_count,
    }
    if success_count != len(results):
        # 失败必须带逐机明细抛错（2026-09-20 exchange 事件根因）：
        # 1) MultiTargetExecutionError.execution_result → PlanExecutor 回写 step.result，
        #    计划详情/审计链能看到每台的 command/exit_code/stdout/stderr；
        # 2) error_message 直接点名失败机器与报错首行，房间回执不再是 "unknown error"。
        detail["message"] = (
            f"服务控制未全部成功: {success_count}/{len(results)} 成功"
            f"；失败目标 {describe_target_failures(results)}"
        )
        raise MultiTargetExecutionError(detail)
    detail["message"] = f"服务控制完成: {success_count}/{len(results)} 成功"
    return detail


def _bg_update_handler(
    plan: ExecutionPlan, step: ExecutionPlanStep, db: Session,
    system_name: str, service_name: str, targets: list[str],
) -> dict[str, Any]:
    """蓝绿更新步骤：每台独立六段式（探测→上传→更新→验证→切换→复验/回滚）。

    包定位：优先步骤参数 package_name（文件中心），由 package_path 解析为
    OPS 本机路径；无包时 skip_upload（假定 standby 目录已有 server.zip）。
    """
    from app.services.approval_executor import (
        MultiTargetExecutionError,
        describe_target_failures,
    )
    from app.services.blue_green import execute_blue_green_update
    from app.services.package_retention import package_path

    params = step.parameters or {}
    package_name = _pick_step_param(params, "package_name") or plan.package_name or ""
    local_package = None
    if package_name:
        local_package = package_path(package_name)

    ctx = _approver_ctx(plan)
    results = []
    for server_name in targets:
        try:
            r = execute_blue_green_update(
                db, server_name, system_name, service_name, local_package, ctx,
            )
            results.append({
                "server": r.server,
                "ok": r.ok,
                "switched_to": r.switched_to,
                "rolled_back": r.rolled_back,
                "steps": r.steps,
                "error": r.error,
            })
        except Exception as e:  # noqa: BLE001
            results.append({"server": server_name, "ok": False, "error": str(e)})

    success_count = sum(1 for r in results if r.get("ok"))
    rolled = [r.get("server") for r in results if r.get("rolled_back")]
    detail = {
        "action": "SERVICE_CONTROL",
        "control_action": "bg-update",
        "system": system_name,
        "service": service_name,
        "package_name": package_name or "(standby 已有包)",
        "targets": targets,
        "results": results,
        "success_count": success_count,
        "fail_count": len(results) - success_count,
        "rolled_back_servers": rolled,
    }
    if success_count != len(results):
        # 与 SERVICE_CONTROL 同口径：明细随异常回写 step.result，消息点名失败机器
        detail["message"] = (
            f"蓝绿更新未全部成功: {success_count}/{len(results)}"
            + (f"，已自动回滚 {len(rolled)} 台（{rolled}）" if rolled else "")
            + f"；失败目标 {describe_target_failures(results)}"
        )
        raise MultiTargetExecutionError(detail)
    detail["message"] = f"蓝绿更新完成: {success_count}/{len(results)}"
    return detail


def _approver_ctx(plan: ExecutionPlan):
    """构建一个最小 ctx 对象，用于复用服务器工具层。"""
    class _Ctx:
        username = plan.approved_by or "system"
        token_owner = plan.approved_by or "system"
    return _Ctx()


def _health_check_handler(plan: ExecutionPlan, step: ExecutionPlanStep, db: Session) -> dict[str, Any]:
    """健康检查步骤。复用 run_health_check。"""
    from app.services.approval_executor import (
        MultiTargetExecutionError,
        describe_target_failures,
        first_line,
    )
    from app.services.tool_adapters.server_tools import run_health_check

    params = step.parameters or {}
    system_name = _pick_step_param(params, "system_name", "system") or plan.system_name
    service_name = _pick_step_param(params, "service_name", "service") or plan.service_name
    targets = _step_targets(plan, params)
    ctx = _approver_ctx(plan)

    results = []
    for server_name in targets:
        try:
            hc = run_health_check(
                {"server": server_name, "system": system_name, "service": service_name},
                ctx, db,
            )
            entry = {
                "server": server_name,
                "ok": bool(hc.get("healthy")),
                "exit_code": hc.get("exit_code"),
                # 健康检查失败证据（原实现只留 exit_code，stdout/stderr 全丢）：
                # 压成首行回传，审计链能看到哪台、什么命令、报了什么。
                "stdout": first_line(hc.get("stdout")),
                "stderr": first_line(hc.get("stderr")),
            }
            if not entry["ok"]:
                tail = first_line(hc.get("stderr")) or first_line(hc.get("stdout"))
                entry["error"] = (
                    f"健康检查未通过（exit_code={hc.get('exit_code')}）"
                    + (f"：{tail}" if tail else "")
                )
            results.append(entry)
        except Exception as e:
            results.append({"server": server_name, "ok": False, "error": str(e)})

    success_count = sum(1 for r in results if r.get("ok"))
    detail = {
        "action": "HEALTH_CHECK",
        "results": results,
        "success_count": success_count,
        "fail_count": len(results) - success_count,
    }
    if success_count != len(results):
        detail["message"] = (
            f"健康检查未全部通过: {success_count}/{len(results)} 通过"
            f"；失败目标 {describe_target_failures(results)}"
        )
        raise MultiTargetExecutionError(detail)
    detail["message"] = f"健康检查通过: {success_count}/{len(results)}"
    return detail


def _release_handler(plan: ExecutionPlan, step: ExecutionPlanStep, db: Session) -> dict[str, Any]:
    """发布步骤。复用共享执行函数 execute_release，不触发旧审批工具。"""
    from app.services.approval_executor import execute_release

    params = step.parameters or {}
    payload = {
        "system_name": params.get("system_name") or plan.system_name,
        "service_name": params.get("service_name") or plan.service_name,
        "environment": params.get("environment") or plan.environment,
        "targets": _step_targets(plan, params),
        "action_parameters": params.get("action_parameters", {}),
    }
    package_name = params.get("package_name") or plan.package_name or ""
    return execute_release(db, payload, operator=plan.approved_by or "system", package_name=package_name)


def _rollback_handler(plan: ExecutionPlan, step: ExecutionPlanStep, db: Session) -> dict[str, Any]:
    """回滚步骤。复用共享执行函数 execute_rollback。"""
    from app.services.approval_executor import execute_rollback

    params = step.parameters or {}
    payload = {
        "targets": _step_targets(plan, params),
        "action_parameters": params.get("action_parameters", {}),
    }
    return execute_rollback(db, payload, operator=plan.approved_by or "system")


def _dml_handler(plan: ExecutionPlan, step: ExecutionPlanStep, db: Session) -> dict[str, Any]:
    """DML 步骤。复用共享执行函数 execute_dml。"""
    from app.services.approval_executor import execute_dml

    params = step.parameters or {}
    payload = {
        "targets": _step_targets(plan, params),
        "action_parameters": params.get("action_parameters", {}),
    }
    return execute_dml(db, payload, operator=plan.approved_by or "system")


def _package_cleanup_handler(plan: ExecutionPlan, step: ExecutionPlanStep, db: Session) -> dict[str, Any]:
    """包清理步骤。复用共享执行函数 execute_package_cleanup。"""
    from app.services.approval_executor import execute_package_cleanup

    params = step.parameters or {}
    payload = {
        "action_parameters": params.get("action_parameters", {}),
        "targets": _step_targets(plan, params),
    }
    return execute_package_cleanup(db, payload, operator=plan.approved_by or "system")


def _file_upload_handler(plan: ExecutionPlan, step: ExecutionPlanStep, db: Session) -> dict[str, Any]:
    """Upload a package step using the same internal executor as direct approvals."""
    from types import SimpleNamespace
    from app.services.approval_executor import ApprovalExecutor

    params = step.parameters or {}
    action_parameters = dict(params.get("action_parameters") or {})
    if action_parameters.pop("defer_package_from_dependency", False):
        # 包来自前置 MATRIX_PULL 步骤，创建时未冻结，执行时从依赖结果
        # 回填 package_name 及其校验和（sha256/size 来自 pull 结果，
        # 是该包在执行时点的唯一可信对账值）
        package_info = _dependency_package_info(plan, step)
        package_name = package_info.get("package_name") or ""
        if not package_name:
            raise ValueError(
                "FILE_UPLOAD 步骤依赖 MATRIX_PULL 未产生 package_name，无法执行上传"
            )
        action_parameters["package_name"] = package_name
        pulled_sha = package_info.get("sha256") or ""
        if pulled_sha and not action_parameters.get("expected_sha256"):
            action_parameters["expected_sha256"] = pulled_sha
        pulled_size = package_info.get("size_bytes")
        if pulled_size and not action_parameters.get("expected_size_bytes"):
            action_parameters["expected_size_bytes"] = int(pulled_size)
    targets = _step_targets(plan, params)
    if not targets:
        # 失败文案要能直接指导下一步：空 targets 是建单期缺陷，不是权限/附件问题
        raise ValueError(
            "文件上传操作需要至少一个目标服务器：FILE_UPLOAD 步骤的 targets 为空，"
            "计划级 targets 也为空——请在建单时把 targets 放到步骤顶层或计划 args，"
            "不要只写在 action_parameters 里"
        )
    payload = {
        "system_name": params.get("system_name") or plan.system_name,
        "service_name": params.get("service_name") or plan.service_name,
        "targets": targets,
        "action_parameters": action_parameters,
    }
    approval = SimpleNamespace(approved_by=plan.approved_by or "system")
    return ApprovalExecutor(db)._execute_file_upload(approval, payload)


def _matrix_pull_handler(plan: ExecutionPlan, step: ExecutionPlanStep, db: Session) -> dict[str, Any]:
    """Matrix 附件拉取步骤：从房间拉取最新媒体包入库（SHA256）。

    复用 MCP 工具同一核心实现（pull_matrix_attachment_core），计划审批
    已覆盖本步骤，无需再次 confirm_text。结果中的 package_name / sha256
    供后续 RELEASE 步骤通过依赖回填使用。

    参数层级兼容（2026-09-01）：agent 常按其他步骤惯例把业务参数嵌在
    action_parameters 里传（实测 plan 5e8f3551 case），而 MATRIX_PULL 的
    语义就是"拉取触发本次工单的那条消息的附件"——因此 room_id/sender
    缺省时回退到计划自身的请求上下文（conversation_id/request_sender_id）。
    """
    from app.services.tool_adapters.matrix_tools import pull_matrix_attachment_core

    params = step.parameters or {}
    action_parameters = params.get("action_parameters") or {}
    if not isinstance(action_parameters, dict):
        action_parameters = {}

    def _pick(key: str, *fallbacks: str) -> str:
        # 顶层 → action_parameters → 显式 fallback 键 → 计划请求上下文
        value = str(params.get(key) or "").strip()
        if not value:
            value = str(action_parameters.get(key) or "").strip()
        for fallback in fallbacks:
            if not value:
                value = str(params.get(fallback) or "").strip()
            if not value:
                value = str(action_parameters.get(fallback) or "").strip()
        return value

    room_id = _pick("room_id")
    if not room_id:
        room_id = str(plan.conversation_id or "").strip()
    sender = _pick("sender", "sender_matrix_id", "sender_id")
    if not sender:
        sender = str(plan.request_sender_id or "").strip()
    return pull_matrix_attachment_core(
        db,
        room_id=room_id,
        sender=sender,
        minutes=params.get("minutes", action_parameters.get("minutes")),
        filename_hint=_pick("filename", "filename_hint"),
        system=_pick("system_name", "system") or str(plan.system_name or ""),
        service=_pick("service_name", "service") or str(plan.service_name or ""),
        overwrite=bool(params.get("overwrite", action_parameters.get("overwrite", False))),
        uploaded_by=plan.approved_by or "system",
        homeserver_url=_pick("homeserver_url"),
        access_token=_pick("access_token"),
    )


def _dependency_package_info(plan: ExecutionPlan, step: ExecutionPlanStep) -> dict:
    """从依赖步骤（如 MATRIX_PULL）的执行结果中提取包信息。

    返回 {"package_name": ..., "sha256": ..., "size_bytes": ...}；无可用
    结果时返回空 dict。pull 结果的 sha256/size 是执行时唯一可信的包
    校验值——deferred FILE_UPLOAD 步骤用它注入 expected_sha256，确保
    “上传的一定是 pull 拉到的那个包”，防止执行间隙文件中心同名包被
    其他流程再次替换（fail-closed 对账）。
    """
    by_key = {s.step_key: s for s in plan.steps}
    for dep in step.dependencies or []:
        dep_step = by_key.get(dep)
        result = getattr(dep_step, "result", None) or {}
        package_name = str(result.get("package_name") or "").strip()
        if package_name:
            return {
                "package_name": package_name,
                "sha256": str(result.get("sha256") or "").strip(),
                "size_bytes": result.get("size_bytes"),
            }
    return {}


def _dependency_package_name(plan: ExecutionPlan, step: ExecutionPlanStep) -> str:
    """从依赖步骤的执行结果中回填 package_name（如 MATRIX_PULL → RELEASE）。

    计划 manifest 在审批时冻结，而拉取到的包名只有运行时才知道；
    因此 RELEASE 步骤未显式指定 package_name 时，按依赖顺序查找
    前置步骤结果里的 package_name。
    """
    return _dependency_package_info(plan, step).get("package_name") or ""


def _release_handler(plan: ExecutionPlan, step: ExecutionPlanStep, db: Session) -> dict[str, Any]:
    """发布步骤。复用共享执行函数 execute_release，不触发旧审批工具。"""
    from app.services.approval_executor import execute_release

    params = step.parameters or {}
    payload = {
        "system_name": params.get("system_name") or plan.system_name,
        "service_name": params.get("service_name") or plan.service_name,
        "environment": params.get("environment") or plan.environment,
        "targets": _step_targets(plan, params),
        "action_parameters": params.get("action_parameters", {}),
    }
    package_name = params.get("package_name") or plan.package_name or _dependency_package_name(plan, step)
    return execute_release(db, payload, operator=plan.approved_by or "system", package_name=package_name)


def _kernel_action_handler(plan: ExecutionPlan, step: ExecutionPlanStep, db: Session) -> dict[str, Any]:
    """Kernel remediation step: only runs on an approved plan with an independent approver."""
    from app.services.approval_executor import MultiTargetExecutionError
    from app.services.kernel_remediation import (
        assert_independent_kernel_plan,
        execute_kernel_action,
        record_kernel_exception,
    )

    assert_independent_kernel_plan(plan)
    action_type = str(step.action_type or "").strip().upper()
    params = dict(step.parameters or {})
    # parameters 顶层与 action_parameters 两处都接受；后者用于兼容旧约定。
    nested = params.pop("action_parameters", None)
    if isinstance(nested, dict):
        params = {**nested, **params}
    targets = _step_targets(plan, step.parameters or {})
    if not targets:
        raise ValueError(f"{action_type} 操作需要至少一个目标服务器")
    if action_type == "KERNEL_EXCEPTION":
        return record_kernel_exception(db, plan.approved_by or "system", {**params, "targets": targets})
    try:
        return execute_kernel_action(
            db, action_type, params, targets,
            operator=plan.approved_by or "system", plan_id=plan.id, step_key=step.step_key,
        )
    except MultiTargetExecutionError:
        raise


STEP_HANDLERS: dict[str, StepHandler] = {
    "SERVICE_CONTROL": _service_control_handler,
    "HEALTH_CHECK": _health_check_handler,
    "RELEASE": _release_handler,
    "ROLLBACK": _rollback_handler,
    "DML": _dml_handler,
    "PACKAGE_CLEANUP": _package_cleanup_handler,
    "FILE_UPLOAD": _file_upload_handler,
    "MATRIX_PULL": _matrix_pull_handler,
    "TLS_MITIGATE": _kernel_action_handler,
    "KERNEL_INSTALL": _kernel_action_handler,
    "HOST_REBOOT": _kernel_action_handler,
    "KERNEL_VERIFY": _kernel_action_handler,
    "KERNEL_ROLLBACK": _kernel_action_handler,
    "MITIGATION_REMOVE": _kernel_action_handler,
    "KERNEL_EXCEPTION": _kernel_action_handler,
}


class PlanExecutor:
    """审批后执行器：按顺序执行执行计划的全部步骤。"""

    def __init__(self, db: Session, handlers: dict[str, StepHandler] | None = None):
        self.db = db
        self._handlers = dict(STEP_HANDLERS if handlers is None else handlers)

    def execute(
        self,
        plan_id: str,
        job_id: str | None = None,
        result_builder: Callable[[ExecutionPlan], dict[str, Any]] | None = None,
    ) -> ExecutionPlan | None:
        """执行已审批的计划。返回更新后的 ExecutionPlan。

        - PENDING_APPROVAL / REJECTED / EXPIRED：直接返回，不执行。
        - SUCCEEDED / FAILED / PARTIAL_FAILED：直接返回（终态）。
        - APPROVED：置 RUNNING 并顺序执行步骤。
        - RUNNING：恢复执行；若存在 RUNNING 残留步骤则标记 FAILED。

        ``job_id`` 给定时复用调用方已入队的 OperationJob（异步受理路径：
        入队与执行解耦），不再新建 job；``result_builder`` 给定时把完整
        结果载荷（与同步返回同构）写进 ``job.result_json``，供后台任务
        完成后由 ops.get_job_status 读取。两者都缺省时保持旧行为不变。
        """
        plan = self.db.query(ExecutionPlan).filter(
            ExecutionPlan.id == plan_id
        ).first()
        if not plan:
            return None
        if plan.status == "PENDING_APPROVAL":
            return plan
        if plan.status in ("SUCCEEDED", "FAILED", "PARTIAL_FAILED", "REJECTED", "EXPIRED"):
            return plan

        # P0 执行前硬闸：与 prepare/consume 同一套规则，基于数据库中的真实步骤
        # 重新规范化（动作白名单、依赖存在且无环），并聚合计划级与所有嵌套步骤
        # targets 做环境隔离校验。拒绝时不置 RUNNING、不创建 job、不调用任何 handler。
        from app.services.execution_plan import (
            SUPPORTED_ACTION_TYPES,
            PlanValidationError,
            _normalize_steps,
            _step_declared_targets,
            validate_targets_in_environment,
        )
        raw_for_check = [
            {
                "step_key": s.step_key,
                "action_type": s.action_type,
                "parameters": s.parameters or {},
                "dependencies": s.dependencies or [],
            }
            for s in plan.steps
        ]
        manifest_steps = (plan.manifest or {}).get("steps") or []
        if manifest_steps and len(manifest_steps) != len(raw_for_check):
            plan.failure_reason = "执行被拒绝：存储的 manifest 步骤数与计划步骤数不一致"
            self.db.commit()
            return plan
        try:
            normalized = _normalize_steps(raw_for_check)
            _normalize_steps(manifest_steps) if manifest_steps else None
            if any(s.action_type not in SUPPORTED_ACTION_TYPES for s in plan.steps):
                raise PlanValidationError("包含不支持的步骤类型")
            aggregate = set()
            for raw in raw_for_check:
                aggregate |= _step_declared_targets(raw.get("parameters") or {})
            for m in manifest_steps or []:
                if isinstance(m, dict):
                    aggregate |= _step_declared_targets(m.get("parameters") or {})
            aggregate |= {str(t).strip() for t in (plan.targets or []) if str(t or "").strip()}
            validate_targets_in_environment(
                self.db, plan.system_name or "", plan.environment or "", sorted(aggregate), phase="execute"
            )
        except (PlanValidationError, ValueError) as exc:
            plan.failure_reason = str(exc)
            self.db.commit()
            return plan

        if plan.status == "RUNNING":
            running_steps = [s for s in plan.steps if s.status == "RUNNING"]
            if running_steps:
                plan.status = "FAILED"
                plan.failure_reason = (
                    f"计划处于 RUNNING 且步骤 {running_steps[0].step_key} 未完成，"
                    "无法安全恢复，请创建新计划重新审批"
                )
                self.db.commit()
                self.db.refresh(plan)
                return plan
            # 无残留 RUNNING 步骤 → 继续从 PENDING 步骤恢复

        if plan.status == "APPROVED":
            plan.status = "RUNNING"
        plan.started_running_at = None  # 无此字段，忽略

        # 计划级 OperationJob 审计记录：优先复用调用方已入队的 job
        job = None
        if job_id:
            job = self.db.query(OperationJob).filter(OperationJob.id == job_id).first()
        if job is None:
            job = OperationJob(
                job_type="execution_plan",
                source="execution_plan",
                source_tool="ops.approval.execute_plan",
                title=f"执行计划: {plan.id}",
                status="running",
                progress=10,
                risk_level=plan.risk_level or "high",
                operator=plan.approved_by or "system",
                target=plan.system_name or None,
                request_json=plan.manifest or {},
            )
            self.db.add(job)
            self.db.flush()
        else:
            job.status = "running"
            job.progress = max(job.progress or 0, 10)
            if job.started_at is None:
                job.started_at = _utcnow()
        plan.execution_job_id = job.id
        self.db.commit()
        self.db.refresh(plan)

        # Kernel remediation is fail-fast by construction: a failed install,
        # reboot or health gate must stop the plan before the next host/step.
        from app.services.kernel_security import KERNEL_ACTION_TYPES

        has_kernel_step = any(str(getattr(s, "action_type", "") or "").strip().upper() in KERNEL_ACTION_TYPES for s in (plan.steps or []))
        if has_kernel_step and bool((plan.policy or {}).get("continue_on_error", False)):
            plan.policy = {**(plan.policy or {}), "continue_on_error": False}
            self.db.commit()
        continue_on_error = False if has_kernel_step else bool((plan.policy or {}).get("continue_on_error", False))
        by_key = {s.step_key: s for s in plan.steps}

        try:
            self._run_steps(plan, by_key, continue_on_error, job)
            final_status = self._final_status(plan)
            plan.status = final_status
            job.status = "success" if final_status == "SUCCEEDED" else "failed"
            job.progress = 100
            if final_status != "SUCCEEDED":
                failed = next((s for s in plan.steps if s.status == "FAILED"), None)
                if failed:
                    plan.failure_reason = failed.error_message
                    job.error_message = failed.error_message
            job.result_json = self._job_result(plan, final_status, result_builder)
            job.finished_at = _utcnow()
        except Exception as e:
            plan.status = "FAILED"
            plan.failure_reason = str(e)
            job.status = "failed"
            job.progress = 100
            job.error_message = str(e)
            job.result_json = self._job_result(plan, "FAILED", result_builder)
            job.finished_at = _utcnow()

        self.db.commit()
        self.db.refresh(plan)
        return plan

    @staticmethod
    def _job_result(
        plan: ExecutionPlan,
        final_status: str,
        result_builder: Callable[[ExecutionPlan], dict[str, Any]] | None,
    ) -> dict[str, Any]:
        """job.result_json 载荷：有 result_builder 时写完整结果，否则保持旧摘要结构。"""
        if result_builder is not None:
            try:
                payload = result_builder(plan)
                if isinstance(payload, dict):
                    return payload
            except Exception:
                logger.exception("构建执行计划结果载荷失败，回退为摘要结构")
        return {
            "plan_status": final_status,
            "steps": [
                {"step_key": s.step_key, "status": s.status}
                for s in plan.steps
            ],
        }

    def _run_steps(
        self,
        plan: ExecutionPlan,
        by_key: dict[str, ExecutionPlanStep],
        continue_on_error: bool,
        job: OperationJob,
    ) -> None:
        """按声明顺序执行 PENDING 步骤，并逐步骤推进会外层 OperationJob 进度。"""
        # 进度基线：预留 worker 启动/审批后起跑段，step 阶段落在 10..90
        total = max(1, len(plan.steps))

        def _bump_progress():
            done = sum(1 for s in plan.steps if s.status in ("SUCCEEDED", "FAILED", "SKIPPED"))
            target = 10 + round(done * 80 / total)
            if target > (job.progress or 0):
                job.progress = min(90, target)
                self.db.commit()

        for step in plan.steps:
            if step.status in ("SUCCEEDED", "SKIPPED"):
                continue
            if step.status == "PENDING":
                pass  # 正常执行
            else:
                # 其他状态（如 FAILED）在恢复场景不应重复执行
                continue

            # 检查依赖
            dep_blocked = False
            for dep in step.dependencies or []:
                dep_step = by_key.get(dep)
                if dep_step is None:
                    step.status = "FAILED"
                    step.error_message = f"依赖步骤不存在: {dep}"
                    step.finished_at = _utcnow()
                    dep_blocked = True
                    break
                if dep_step.status in ("FAILED", "SKIPPED"):
                    dep_blocked = True
                    break
                if dep_step.status != "SUCCEEDED":
                    dep_blocked = True
                    break
            if dep_blocked:
                step.status = "SKIPPED"
                step.finished_at = _utcnow()
                self.db.commit()
                _bump_progress()
                continue

            # 执行步骤
            step.status = "RUNNING"
            step.attempt_count = (step.attempt_count or 0) + 1
            step.started_at = _utcnow()
            self.db.commit()
            self.db.refresh(step)

            try:
                handler = self._handlers.get(step.action_type)
                if handler is None:
                    raise ValueError(f"未知步骤类型: {step.action_type}")
                result = handler(plan, step, self.db)
                step.result = result
                step.status = "SUCCEEDED"
                step.error_message = None
                step.finished_at = _utcnow()
            except Exception as e:
                step.status = "FAILED"
                step.error_message = str(e)
                execution_result = getattr(e, "execution_result", None)
                if isinstance(execution_result, dict):
                    step.result = execution_result
                step.finished_at = _utcnow()
                self.db.commit()
                _bump_progress()
                if not continue_on_error:
                    return  # 停止执行后续步骤

            self.db.commit()
            self.db.refresh(step)
            _bump_progress()

    def _final_status(self, plan: ExecutionPlan) -> str:
        """根据步骤状态计算计划终态。"""
        statuses = [s.status for s in plan.steps]
        if all(s == "SUCCEEDED" for s in statuses):
            return "SUCCEEDED"
        if any(s == "FAILED" for s in statuses):
            # 有失败步骤：若还有独立步骤成功过，则 PARTIAL_FAILED，否则 FAILED
            succeeded = any(s == "SUCCEEDED" for s in statuses)
            partial_step = any(
                s.status == "FAILED"
                and isinstance(s.result, dict)
                and int(s.result.get("success_count") or 0) > 0
                for s in plan.steps
            )
            return "PARTIAL_FAILED" if succeeded or partial_step else "FAILED"
        if any(s == "SKIPPED" for s in statuses):
            return "FAILED" if not any(s == "SUCCEEDED" for s in statuses) else "PARTIAL_FAILED"
        # 无失败/跳过，但非全部成功（理论上不该发生）
        return "FAILED"
