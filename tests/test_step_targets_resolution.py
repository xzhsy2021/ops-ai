"""2026-11-16 事故回归：需要 targets 的步骤必须两级读取，且审批回执要显示真实目标。

事故背景（工单 277BC5BC / 计划 e4a46a04d9e04176bf95d0bd36e95095）：
agent 把 FILE_UPLOAD 的 targets 只写在 action_parameters 里、计划级 targets 为空，
旧实现裸读 `params.get("targets")` → 上传步骤抛"文件上传操作需要至少一个目标服务器"，
前序 MATRIX_PULL 已成功，计划 PARTIAL_FAILED。
"""
import uuid

import pytest

from app.db.base import SessionLocal, Base, engine
from app.db.migrations.runner import run_schema_migrations
from app.services import plan_executor
from app.services.execution_plan import ExecutionPlanService, step_approval_details
from app.services.plan_executor import PlanExecutor, _step_targets

_RUN_ID = uuid.uuid4().hex[:8]


@pytest.fixture(scope="module")
def db():
    Base.metadata.create_all(engine)
    run_schema_migrations(engine)
    session = SessionLocal()
    yield session
    session.rollback()
    session.close()


def _prepare(db, suffix, steps, targets=None):
    service = ExecutionPlanService(db)
    plan, short_code = service.prepare(
        room_id=f"!room-{_RUN_ID}-{suffix}:matrix.org",
        request_event_id=f"$evt-{_RUN_ID}-{suffix}:matrix.org",
        content_sha256="a" * 64,
        system_name="payment",
        service_name="api",
        environment="test",
        targets=targets if targets is not None else [],
        steps=steps,
        policy={"continue_on_error": False, "max_retries": 0},
        routing_config_revision=f"rev-{_RUN_ID}-{suffix}",
        routing_ticket_digest=f"ticket-{_RUN_ID}-{suffix}",
        risk_level="high",
        authorized_matrix_users=["@alice:matrix.org"],
    )
    service.consume(
        plan_id=plan.id,
        short_code=short_code,
        approver_matrix_id="@alice:matrix.org",
        room_id=f"!room-{_RUN_ID}-{suffix}:matrix.org",
        approval_event_id=f"$evt-{_RUN_ID}-approve-{suffix}:matrix.org",
    )
    return plan


class _Plan:
    """_step_targets 只需要 plan.targets。"""

    def __init__(self, targets):
        self.targets = targets


# ── _step_targets 本身 ──────────────────────────────────────────────

def test_step_targets_reads_nested_action_parameters():
    params = {"action_parameters": {"targets": ["s1", "s2"]}}
    assert _step_targets(_Plan([]), params) == ["s1", "s2"]


def test_step_targets_prefers_top_level_over_nested():
    params = {"targets": ["top"], "action_parameters": {"targets": ["nested"]}}
    assert _step_targets(_Plan(["plan"]), params) == ["top"]


def test_step_targets_falls_back_to_plan_targets():
    assert _step_targets(_Plan(["plan"]), {}) == ["plan"]


def test_step_targets_accepts_single_string_and_filters_blanks():
    assert _step_targets(_Plan([]), {"targets": "only"}) == ["only"]
    assert _step_targets(_Plan([]), {"targets": ["a", "", "  ", "b"]}) == ["a", "b"]


# ── 执行器：嵌套 targets 能真正传到上传执行器 ────────────────────────

def test_file_upload_step_reads_nested_targets(monkeypatch, db):
    """targets 只写在 action_parameters 时，上传步骤必须照常执行（事故回归）。"""
    captured = {}

    class _Executor:
        def __init__(self, _db):
            pass

        def _execute_file_upload(self, approval, payload):
            captured["targets"] = payload.get("targets")
            return {"success_count": len(payload.get("targets") or [])}

    monkeypatch.setattr(plan_executor, "_dependency_package_info", lambda *a, **k: {})
    monkeypatch.setattr(
        "app.services.approval_executor.ApprovalExecutor", _Executor
    )
    steps = [{
        "step_key": "upload",
        "action_type": "FILE_UPLOAD",
        "parameters": {
            "action_parameters": {
                "package_name": "pkg.tar.gz",
                "remote_path": "/data/web/pkg.tar.gz",
                "targets": ["s1", "s2"],
            }
        },
        "dependencies": [],
    }]
    plan = _prepare(db, "nested-upload", steps)
    result = PlanExecutor(db).execute(plan.id)

    assert result.status == "SUCCEEDED"
    assert captured["targets"] == ["s1", "s2"]


def test_file_upload_step_without_any_targets_fails_with_guidance(monkeypatch, db):
    """两个层级都没有 targets 时，失败文案要直接指导建单。"""
    monkeypatch.setattr(plan_executor, "_dependency_package_info", lambda *a, **k: {})
    steps = [{
        "step_key": "upload",
        "action_type": "FILE_UPLOAD",
        "parameters": {"action_parameters": {"package_name": "pkg.tar.gz"}},
        "dependencies": [],
    }]
    plan = _prepare(db, "no-targets", steps)
    result = PlanExecutor(db).execute(plan.id)

    assert result.status == "FAILED"
    err = result.steps[0].error_message or ""
    assert "不要只写在 action_parameters 里" in err


def test_health_check_reads_nested_targets(monkeypatch, db):
    captured = {}
    monkeypatch.setattr(
        "app.services.tool_adapters.server_tools.run_health_check",
        lambda args, ctx, db_: captured.update(args) or {"healthy": True, "exit_code": 0},
    )
    steps = [{
        "step_key": "health",
        "action_type": "HEALTH_CHECK",
        "parameters": {"action_parameters": {"targets": ["s9"]}},
        "dependencies": [],
    }]
    plan = _prepare(db, "nested-health", steps)
    PlanExecutor(db).execute(plan.id)
    assert captured.get("server") == "s9"


# ── 审批回执：目标必须显示真实值 ────────────────────────────────────

def test_file_upload_approval_details_show_nested_targets():
    details = step_approval_details(
        "FILE_UPLOAD",
        {"action_parameters": {"package_name": "p.tar.gz", "targets": ["s1"]}},
        default_targets=None,
    )
    assert details["targets"] == ["s1"]
    assert details["package_name"] == "p.tar.gz"


def test_file_upload_approval_details_fall_back_to_plan_targets():
    details = step_approval_details("FILE_UPLOAD", {}, default_targets=["plan-s"])
    assert details["targets"] == ["plan-s"]


# ── 建单期规范化：targets 上提到步骤顶层 ────────────────────────────

def _mctx():
    from app.services.message_context import MessageContext

    return MessageContext(
        channel="matrix",
        channel_account_id="default",
        conversation_id="!room:example.com",
        message_id="$evt:example.com",
        sender_id="@sender:example.com",
        content_sha256="3" * 64,
    )


def test_normalize_promotes_nested_file_upload_targets():
    from app.services.tool_adapters.approval_tools import _normalize_matrix_pull_steps

    steps = [{
        "step_key": "upload",
        "action_type": "FILE_UPLOAD",
        "parameters": {
            "action_parameters": {
                "package_name": "pkg.tar.gz",
                "targets": ["47.84.58.154-量化测试"],
            }
        },
        "dependencies": ["pull"],
    }]
    normalized = _normalize_matrix_pull_steps(steps, _mctx())
    params = normalized[0]["parameters"]
    assert params["targets"] == ["47.84.58.154-量化测试"]
    # action_parameters 原样保留（执行器仍会读 remote_path 等）
    assert params["action_parameters"]["package_name"] == "pkg.tar.gz"


def test_normalize_backfills_file_upload_targets_from_plan_args():
    """步骤与计划级都缺 targets 时，从计划级 args 补全（事故另一种变形）。"""
    from app.services.tool_adapters.approval_tools import _normalize_matrix_pull_steps

    steps = [{
        "step_key": "upload",
        "action_type": "FILE_UPLOAD",
        "parameters": {"action_parameters": {"package_name": "pkg.tar.gz"}},
        "dependencies": [],
    }]
    normalized = _normalize_matrix_pull_steps(steps, _mctx(), {"targets": ["s1"]})
    assert normalized[0]["parameters"]["targets"] == ["s1"]


def test_normalize_keeps_top_level_file_upload_targets_untouched():
    from app.services.tool_adapters.approval_tools import _normalize_matrix_pull_steps

    steps = [{
        "step_key": "upload",
        "action_type": "FILE_UPLOAD",
        "parameters": {"targets": ["top"], "action_parameters": {"targets": ["nested"]}},
        "dependencies": [],
    }]
    normalized = _normalize_matrix_pull_steps(steps, _mctx(), {"targets": ["plan"]})
    assert normalized[0]["parameters"]["targets"] == ["top"]

