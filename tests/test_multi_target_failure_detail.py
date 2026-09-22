"""多目标步骤失败必须回传逐机明细（2026-09-20 exchange 事件回归）。

事故现场：计划 3161a25d step-3 / 873cbe85 step-1 都是 exchange「两台里 1 台失败」，
文案同为 `服务控制未全部成功: 1/2 成功 ([unknown error])`。两条根因：

1. `_control_single_server` 远端命令非零退出时返回的 dict 只有
   exit_code/stdout/stderr，没有 error 字段；批次汇总只读 error → 兜底
   "unknown error"，既看不出哪台机器，也看不出哪条命令、报了什么。
2. handler 用裸 RuntimeError 抛出，异常上没有 execution_result → PlanExecutor
   不写 step.result → 审计链里失败步骤 result 为 NULL，逐机 stdout/stderr 全丢。

修复后：单机结果必带 error（exit_code + stderr/stdout 首行）；多目标未全成功时
抛 MultiTargetExecutionError 并携带完整 detail，step.result 保留逐机明细，
error_message/failure_reason 直接点名失败目标。
"""
import uuid

import pytest

from app.db.base import SessionLocal, Base, engine
from app.db.migrations.runner import run_schema_migrations
from app.services.approval_executor import (
    ApprovalExecutor,
    describe_target_failure,
    describe_target_failures,
)
from app.services.execution_plan import ExecutionPlanService
from app.services.plan_executor import PlanExecutor

_RUN_ID = uuid.uuid4().hex[:8]


class _FakeSSH:
    """最小 SSH 假实现：记录命令、返回预设 exit/stdout/stderr。"""

    def __init__(self, code=0, out="", err=""):
        self.code, self.out, self.err = code, out, err
        self.commands: list[str] = []
        self.closed = False

    def exec(self, command, timeout=None):
        self.commands.append(command)
        return self.code, self.out, self.err

    def close(self):
        self.closed = True


# ── 1. 单机结果 → 一行可定位的失败原因 ──

def test_describe_target_failure_falls_back_to_exit_code_and_stderr():
    """非零退出的裸结果（无 error）不再退化成 unknown error。"""
    text = describe_target_failure({
        "server": "ex-02", "ok": False, "exit_code": 1,
        "stdout": "", "stderr": "\npermission denied while trying to connect to the Docker daemon\nmore",
    })
    assert text == "ex-02: 命令退出码 1：permission denied while trying to connect to the Docker daemon"
    assert "unknown error" not in text


def test_describe_target_failure_prefers_explicit_error():
    text = describe_target_failure({"server": "ex-02", "ok": False, "error": "服务配置未找到: exchange/api"})
    assert text == "ex-02: 服务配置未找到: exchange/api"


def test_describe_target_failure_without_any_detail_is_explicit():
    """连 exit_code 都没有时必须自述"缺详情"，而不是伪装成某台机器的报错。"""
    assert "无错误详情" in describe_target_failure({"server": "ex-02", "ok": False})


def test_describe_target_failures_only_lists_failed_targets():
    results = [
        {"server": "ex-01", "ok": True, "exit_code": 0},
        {"server": "ex-02", "ok": False, "exit_code": 1, "stderr": "boom"},
    ]
    assert describe_target_failures(results) == "ex-02: 命令退出码 1：boom"


# ── 2. `_control_single_server`：非零退出必须带 error，且证据不再被 500 截断 ──

def test_control_single_server_reports_nonzero_exit(monkeypatch):
    from app.services.tool_adapters import server_tools as st

    long_err = "registry pull failed: unauthorized\n" + ("x" * 1200)
    ssh = _FakeSSH(code=1, out="", err=long_err)
    monkeypatch.setattr(st, "get_service_config", lambda params, ctx, db: {
        "found": True,
        "template": "docker_compose",
        "template_variables": {"compose_dir": "/data/app", "compose_file": "docker-compose.yml"},
    })
    monkeypatch.setattr(st, "_connect", lambda name: (ssh, {"name": name}))
    monkeypatch.setattr(st, "_check_remote_dir_exists", lambda conn, base: (True, ""))
    monkeypatch.setattr(st, "run_health_check", lambda args, ctx, db: {"healthy": True, "exit_code": 0})

    result = ApprovalExecutor(None)._control_single_server("ex-02", "exchange", "api", "stop", object())

    assert result["ok"] is False
    assert result["exit_code"] == 1
    assert "命令退出码 1" in result["error"]
    assert "registry pull failed: unauthorized" in result["error"]
    # 证据容量：500 字符截断会丢掉远端关键报错行
    assert len(result["stderr"]) > 1000
    assert result["command"].startswith("cd /data/app && docker compose")
    assert ssh.closed is True


# ── 3. 计划链路：1/2 成功 → PARTIAL_FAILED，且 step.result 保留逐机明细 ──

@pytest.fixture(scope="module")
def db():
    Base.metadata.create_all(engine)
    run_schema_migrations(engine)
    session = SessionLocal()
    yield session
    session.rollback()
    session.close()


def _prepare(db, suffix, steps, targets):
    service = ExecutionPlanService(db)
    room = f"!room-{_RUN_ID}-{suffix}:matrix.org"
    event = f"$evt-{_RUN_ID}-{suffix}:matrix.org"
    plan, short_code = service.prepare(
        room_id=room,
        request_event_id=event,
        content_sha256="a" * 64,
        # 用 conftest 已种环境隔离的 system（exchange 未种，prepare 会 fail-closed）
        system_name="payment",
        service_name="api",
        environment="test",
        targets=targets,
        steps=steps,
        policy={"continue_on_error": False, "max_retries": 0},
        routing_config_revision=f"rev-{_RUN_ID}-{suffix}",
        routing_ticket_digest=f"ticket-{_RUN_ID}-{suffix}",
        risk_level="high",
        authorized_matrix_users=["@alice:matrix.org"],
    )
    consumed = service.consume(
        plan_id=plan.id,
        short_code=short_code,
        approver_matrix_id="@alice:matrix.org",
        room_id=room,
        approval_event_id=f"{event}-approve",
    )
    assert consumed is not None
    return consumed


def test_partial_service_control_keeps_results_and_names_failed_target(db, monkeypatch):
    """两台里 1 台失败：文案点名失败机器，step.result 保留两台明细。"""

    def fake_control(self, server_name, system, service, action, ctx, **kwargs):
        if server_name == "s2":
            # 关键：裸结果（无 error）——旧代码在这里退化成 unknown error
            return {
                "server": "s2", "ok": False, "action": action,
                "command": "cd /data/exchange && docker compose pull api",
                "exit_code": 1, "stdout": "",
                "stderr": "Error response from daemon: pull access denied for exchange/api",
            }
        return {"server": server_name, "ok": True, "action": action, "exit_code": 0, "stdout": "ok", "stderr": ""}

    monkeypatch.setattr(ApprovalExecutor, "_control_single_server", fake_control)

    steps = [{
        "step_key": "step-1-update",
        "action_type": "SERVICE_CONTROL",
        "parameters": {"control_action": "update", "targets": ["s1", "s2"]},
        "dependencies": [],
    }]
    plan = _prepare(db, "svc-partial", steps, ["s1", "s2"])
    result = PlanExecutor(db).execute(plan.id)

    step = result.steps[0]
    assert step.status == "FAILED"
    # 1) 文案不再有兜底 "unknown error"，直接点名机器与报错
    message = step.error_message or ""
    assert "unknown error" not in message
    assert "1/2 成功" in message
    assert "s2" in message and "pull access denied" in message
    # 2) 失败步骤 result 不再为 NULL：审计链能看到两台各自的 command/exit_code/stdout/stderr
    assert isinstance(step.result, dict)
    assert step.result["success_count"] == 1 and step.result["fail_count"] == 1
    by_server = {r["server"]: r for r in step.result["results"]}
    assert by_server["s1"]["ok"] is True
    assert by_server["s2"]["exit_code"] == 1
    assert by_server["s2"]["command"].startswith("cd /data/exchange")
    assert "pull access denied" in by_server["s2"]["stderr"]
    # 3) 部分成功 → PARTIAL_FAILED（而不是笼统的 FAILED），失败原因可定位
    assert result.status == "PARTIAL_FAILED"
    assert result.failure_reason == step.error_message


def test_partial_health_check_keeps_per_target_evidence(db, monkeypatch):
    """健康检查失败同样保留逐机 stdout/stderr（原先只留 exit_code）。"""
    from app.services.tool_adapters import server_tools as st

    def fake_health(args, ctx, db):
        if args["server"] == "s2":
            return {"server": "s2", "healthy": False, "exit_code": 1, "stdout": "", "stderr": "no such process: exchange-api"}
        return {"server": "s1", "healthy": True, "exit_code": 0, "stdout": "exchange-api running", "stderr": ""}

    monkeypatch.setattr(st, "run_health_check", fake_health)

    steps = [{
        "step_key": "step-2-health",
        "action_type": "HEALTH_CHECK",
        "parameters": {"targets": ["s1", "s2"]},
        "dependencies": [],
    }]
    plan = _prepare(db, "hc-partial", steps, ["s1", "s2"])
    result = PlanExecutor(db).execute(plan.id)

    step = result.steps[0]
    assert step.status == "FAILED"
    assert "s2" in (step.error_message or "") and "no such process" in (step.error_message or "")
    by_server = {r["server"]: r for r in step.result["results"]}
    assert by_server["s2"]["stderr"] == "no such process: exchange-api"
    assert by_server["s1"]["stdout"] == "exchange-api running"
    assert result.status == "PARTIAL_FAILED"
