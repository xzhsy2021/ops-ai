"""测试 qclaw 审批执行器。"""
import pytest
from app.db.base import Base, SessionLocal, engine
from app.db.migrations.runner import run_schema_migrations
from app.services.action_approval import ActionApprovalService
from app.services.approval_executor import ApprovalExecutor


@pytest.fixture(scope="module")
def db():
    Base.metadata.create_all(engine)
    run_schema_migrations(engine)
    session = SessionLocal()
    yield session
    session.rollback()
    session.close()


def _prepare_approval(db, action_type="RELEASE", **kwargs):
    """创建一个已审批（EXECUTING 状态）的工单。"""
    service = ActionApprovalService(db)
    defaults = dict(
        action_type=action_type,
        tool_name=f"ops.approval.prepare_{action_type.lower()}",
        room_id="!test:example.com",
        request_event_id="$evt:example.com",
        content_sha256="abc123",
        system_name="test-system",
        service_name=None,
        environment="test",
        targets=["server-1"],
        action_parameters={},
        routing_config_revision="rev1",
        routing_ticket_digest="ticket123",
    )
    defaults.update(kwargs)
    approval, short_code = service.prepare(**defaults)
    # 消费审批码使其进入 EXECUTING
    consumed = service.consume(
        approval_id=approval.id,
        short_code=short_code,
        approver_matrix_id="@admin:example.com",
        room_id="!test:example.com",
        approval_event_id="$approval:example.com",
    )
    return consumed


def test_executor_returns_none_for_nonexistent(db):
    """不存在的审批 ID 返回 None。"""
    executor = ApprovalExecutor(db)
    result = executor.execute("nonexistent-id")
    assert result is None


def test_executor_returns_existing_if_not_executing(db):
    """非 EXECUTING 状态的工单直接返回。"""
    import uuid
    from app.db.models import AiActionApproval

    approval = AiActionApproval(
        id=str(uuid.uuid4()),
        action_type="RELEASE",
        tool_name="test",
        status="PENDING_APPROVAL",
    )
    db.add(approval)
    db.commit()

    executor = ApprovalExecutor(db)
    result = executor.execute(approval.id)
    assert result is not None
    assert result.status == "PENDING_APPROVAL"


def test_executor_rejects_unknown_action_type(db):
    """未知操作类型标记为 FAILED。"""
    approval = _prepare_approval(db, action_type="UNKNOWN")
    # 直接修改 action_type 为未知类型
    approval.action_type = "UNKNOWN"
    db.commit()

    executor = ApprovalExecutor(db)
    result = executor.execute(approval.id)
    assert result.status == "FAILED"
    assert "未知" in (result.failure_reason or "")


def test_executor_creates_operation_job(db):
    """执行器创建 OperationJob 记录。"""
    from unittest.mock import patch
    from app.db.models import OperationJob

    approval = _prepare_approval(db, action_type="RELEASE")
    executor = ApprovalExecutor(db)
    with patch.object(executor, "_execute_release", return_value={"action": "RELEASE", "ok": True}):
        result = executor.execute(approval.id)

    # 查找关联的 Job（source 已通用化为 "approval"，见 approval_executor.py）
    job = db.query(OperationJob).filter(
        OperationJob.source == "approval"
    ).order_by(OperationJob.created_at.desc()).first()
    assert job is not None
    assert job.source == "approval"
    assert "RELEASE" in job.title


def test_executor_marks_succeeded_or_failed(db):
    """执行后工单状态为 SUCCEEDED 或 FAILED。"""
    from unittest.mock import patch

    approval = _prepare_approval(db, action_type="RELEASE")
    executor = ApprovalExecutor(db)
    with patch.object(executor, "_execute_release", return_value={"action": "RELEASE", "ok": True}):
        result = executor.execute(approval.id)

    assert result.status in ("SUCCEEDED", "FAILED")
    assert result.executed_at is not None
    if result.status == "SUCCEEDED":
        assert result.execution_result is not None
    else:
        assert result.failure_reason is not None


def test_executor_marks_file_upload_failed_and_preserves_target_results(db, monkeypatch):
    from app.services.tool_adapters import file_transfer_tools

    monkeypatch.setattr(
        file_transfer_tools,
        "upload_file",
        lambda args, ctx, db: (_ for _ in ()).throw(RuntimeError("simulated sftp failure")),
    )
    approval = _prepare_approval(
        db,
        action_type="FILE_UPLOAD",
        action_parameters={
            "package_name": "frontend.tar.gz",
            "remote_path": "/srv/releases/frontend.tar.gz",
        },
    )

    result = ApprovalExecutor(db).execute(approval.id)

    assert result.status == "FAILED"
    assert result.execution_result["action"] == "FILE_UPLOAD"
    assert result.execution_result["fail_count"] == 1
    assert result.failure_reason

def test_executor_marks_service_control_partial_failure_failed(db, monkeypatch):
    """单工单链路同口径：两台里 1 台失败 → 工单 FAILED（不再是假绿 SUCCEEDED）。

    回归（2026-09-20 exchange 事件）：此前 _execute_service_control 只在返回值里
    带 fail_count，工单照样 SUCCEEDED，逐机 stdout/stderr 也进不了失败分支。
    """

    def fake_control(self, server_name, system, service, action, ctx, **kwargs):
        if server_name == "server-2":
            return {
                "server": "server-2", "ok": False, "exit_code": 1,
                "command": "cd /data/app && docker compose pull api",
                "stdout": "", "stderr": "permission denied while trying to connect to the Docker daemon",
            }
        return {"server": server_name, "ok": True, "exit_code": 0, "stdout": "ok", "stderr": ""}

    monkeypatch.setattr(ApprovalExecutor, "_control_single_server", fake_control)
    approval = _prepare_approval(
        db,
        action_type="SERVICE_CONTROL",
        service_name="api",
        targets=["server-1", "server-2"],
        action_parameters={"control_action": "update"},
    )

    result = ApprovalExecutor(db).execute(approval.id)

    assert result.status == "FAILED"
    assert result.execution_result["action"] == "SERVICE_CONTROL"
    assert result.execution_result["success_count"] == 1
    assert result.execution_result["fail_count"] == 1
    # 失败原因点名机器与报错首行（不再有 unknown error）
    assert "server-2" in (result.failure_reason or "")
    assert "permission denied" in (result.failure_reason or "")
    assert "unknown error" not in (result.failure_reason or "")
    by_server = {r["server"]: r for r in result.execution_result["results"]}
    assert by_server["server-2"]["exit_code"] == 1
    assert by_server["server-2"]["stderr"] == "permission denied while trying to connect to the Docker daemon"
    assert by_server["server-2"]["command"].startswith("cd /data/app")

    # 审计链的任务节点读 result_json：失败工单同样要能回放逐机明细
    from app.db.models import OperationJob

    job = db.query(OperationJob).filter(OperationJob.id == result.execution_job_id).first()
    assert job is not None and job.status == "failed"
    assert job.result_json["fail_count"] == 1
    assert "permission denied" in job.result_json["results"][1]["stderr"]


def test_executor_marks_exec_remote_partial_failure_failed(db, monkeypatch):
    """设计稿 §7 用例 10 端到端：4 台中 1 台不可达 → 工单 FAILED，明细完整保留。

    该验收条目此前只被 _execute_exec_remote 的私有用例覆盖（断言返回 dict），
    工单状态从未被端到端验证 → 实际实现返回 SUCCEEDED，验收矩阵形同虚设。
    """
    import hashlib

    from app.services import tool_policy
    from app.services.tool_adapters import server_tools

    class _FakeSSH:
        def exec(self, command, timeout=None):
            return (0, "ok", "")

        def close(self):
            pass

    base = dict(tool_policy.DEFAULT_CAPABILITY_SETTINGS)
    monkeypatch.setattr(tool_policy, "get_capability_settings", lambda db=None: base)

    def _connect(name):
        if name == "server-2":
            raise RuntimeError("ssh down")
        return _FakeSSH(), {"name": name}

    monkeypatch.setattr(server_tools, "_connect", _connect)

    command = "apt-get update"
    approval = _prepare_approval(
        db,
        action_type="EXEC_REMOTE",
        targets=["server-1", "server-2"],
        action_parameters={
            "command": command,
            "command_sha256": hashlib.sha256(command.encode()).hexdigest(),
            "timeout": 120,
        },
    )

    result = ApprovalExecutor(db).execute(approval.id)

    assert result.status == "FAILED"
    assert result.execution_result["action"] == "EXEC_REMOTE"
    assert result.execution_result["success_count"] == 1
    assert result.execution_result["fail_count"] == 1
    assert "server-2" in (result.failure_reason or "")
    assert "ssh down" in (result.failure_reason or "")
    # 成功那台的明细同样保留（人工可续做）
    by_server = {r["server"]: r for r in result.execution_result["results"]}
    assert by_server["server-1"]["ok"] is True
    assert "ssh down" in by_server["server-2"]["error"]
