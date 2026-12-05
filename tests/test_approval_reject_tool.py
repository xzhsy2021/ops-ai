"""测试 ops.approval.reject_plan MCP 工具：拒绝执行计划的状态机与审计。

覆盖：待审批计划成功拒绝为 REJECTED、已终态计划幂等、计划不存在返回错误，
以及拒绝人身份与可选拒绝原因的落库。
"""
import pytest

from app.db.base import SessionLocal, Base, engine
from app.db.migrations.runner import run_schema_migrations
from app.services.execution_plan import ExecutionPlanService
from app.services.message_context import normalize_message_context
from app.services.tool_context import ToolContext
from app.services.tool_adapters import approval_tools


def _ctx(*, username="ops-agent", scopes=None, **overrides):
    values = {
        "auth_type": "tool_token",
        "scopes": scopes or ["ops:write"],
        "username": username,
        **overrides,
    }
    return ToolContext(**values)


def _message_context(room_id="!room:example.org", event_id="ev-reject-1", sender="@req:example.org"):
    return normalize_message_context(
        {
            "room_id": room_id,
            "request_event_id": event_id,
            "sender_matrix_id": sender,
            "content_sha256": "b" * 64,
        }
    )


def _prepare_plan(db, *, system_name="payment", environment="test"):
    service = ExecutionPlanService(db)
    plan, _ = service.prepare(
        message_context=_message_context(),
        system_name=system_name,
        service_name="api",
        environment=environment,
        targets=["s1"],
        steps=[
            {"step_key": "one", "action_type": "SERVICE_CONTROL", "parameters": {"service": "api", "action": "restart"}},
        ],
        policy={"continue_on_error": False, "max_retries": 0},
        routing_config_revision="rev-1",
        routing_ticket_digest="ticket-1",
        risk_level="high",
        authorized_matrix_users=["@alice:matrix.org"],
    )
    assert plan.status == "PENDING_APPROVAL"
    return plan, service


@pytest.fixture(scope="module")
def db():
    Base.metadata.create_all(engine)
    run_schema_migrations(engine)
    session = SessionLocal()
    yield session
    session.rollback()
    session.close()


def test_reject_pending_plan(db):
    plan, _ = _prepare_plan(db)
    result = approval_tools.approval_reject_plan(
        {"plan_id": plan.id, "reason": "方案调整，暂不实施"},
        _ctx(),
        db,
    )
    assert result["ok"] is True
    assert result["status"] == "REJECTED"
    assert result["rejected_by"] == "matrix:default:ops-agent"
    assert result["reason"] == "方案调整，暂不实施"

    db.expire_all()
    refreshed = ExecutionPlanService(db).get(plan.id)
    assert refreshed.status == "REJECTED"
    assert refreshed.failure_reason == "方案调整，暂不实施"


def test_reject_idempotent_on_terminal_state(db):
    plan, _ = _prepare_plan(db, system_name="crypto", environment="prod")
    first = approval_tools.approval_reject_plan({"plan_id": plan.id, "reason": "否"}, _ctx(), db)
    assert first["ok"] is True
    assert first["status"] == "REJECTED"

    second = approval_tools.approval_reject_plan({"plan_id": plan.id}, _ctx(), db)
    assert second["ok"] is True
    assert second["status"] == "REJECTED"
    # 幂等复拒按实际状态表述（原「已处于终态」措辞对执行中 RUNNING 的工单不成立，
    # 已按 docs/exec-remote-approval-design.md 统一改口径），与
    # ops.approval.reject（单动作工单）保持同一措辞。
    assert second["note"] == "计划当前状态为 REJECTED，仅 PENDING_APPROVAL 可拒绝，未做变更"


def test_reject_missing_plan(db):
    result = approval_tools.approval_reject_plan({"plan_id": "nope"}, _ctx(), db)
    assert result["ok"] is False
    assert result["plan_id"] == "nope"


def test_reject_uses_message_context_sender(db):
    plan, _ = _prepare_plan(db, system_name="dovo", environment="staging")
    result = approval_tools.approval_reject_plan(
        {
            "plan_id": plan.id,
            "message_context": {
                "room_id": "!room:example.org",
                "request_event_id": "ev-reject-2",
                "sender_matrix_id": "@balice:example.org",
                "content_sha256": "c" * 64,
            },
        },
        _ctx(),
        db,
    )
    assert result["ok"] is True
    assert result["rejected_by"] == "matrix:default:@balice:example.org"


def test_tool_is_registered(db):
    """工具已注册到全局 registry，并可通过 registry.call 被 agent 调用。"""
    from app.services.tool_registry import registry

    t = registry.get("ops.approval.reject_plan")
    assert t is not None
    assert t.category == "approval_reject"
    assert t.scopes == ["ops:write"]
    assert t.write is True


def test_tool_callable_via_registry(monkeypatch, db):
    """registry.call 可路由到 reject_plan handler（agent 实际调用路径）。"""
    from app.services.tool_registry import registry

    plan, _ = _prepare_plan(db, system_name="shop", environment="test")
    monkeypatch.setattr("app.services.tool_registry.enforce_tool_policy", lambda *args: {})
    monkeypatch.setattr(
        "app.services.tool_registry.record_tool_call_async",
        lambda **kwargs: "audit-1",
    )
    ctx = ToolContext(auth_type="tool_token", scopes=["ops:write"], username="ops-agent")
    result = registry.call(
        db,
        "ops.approval.reject_plan",
        {"plan_id": plan.id, "reason": "策略调整"},
        ctx,
    )["result"]
    assert result["ok"] is True
    assert result["status"] == "REJECTED"

def test_reject_plan_reports_legacy_tool_plan_instead_of_not_found(db):
    """旧链路 plan（tool_plans）的 id 被拿来 reject 时，必须说清归属。

    2026-09-24 实际踩到：ops.create_deploy_plan 写的 tool_plans 行与
    execution_plans 是两套表，只回"执行计划不存在"会让人以为数据丢了。
    """
    from app.db.models import ToolPlan, ToolPlanEvent

    legacy_id = "legacyplan0000000000000000000001"
    db.add(ToolPlan(
        id=legacy_id,
        plan_type="deploy",
        status="ready",
        created_by="admin",
        source_tool="ops.create_deploy_plan",
        system="crypto-trader",
        service="crypto-trader-web",
        environment="test",
        package_name="crypto-trader-web.tar.gz",
        confirmation={"blockers": []},
        payload={},
    ))
    db.commit()
    try:
        result = approval_tools.approval_reject_plan(
            {"plan_id": legacy_id}, _ctx(), db,
        )
        assert result["ok"] is False
        assert "旧链路" in result["error"] and "tool_plans" in result["error"]
        assert result["legacy_plan"]["plan_type"] == "deploy"
        assert result["legacy_plan"]["status"] == "ready"
        assert "tool_plans" in result["hint"]
        # 只读判定：旧计划原样保留，不被本工具改动
        again = db.query(ToolPlan).filter(ToolPlan.id == legacy_id).first()
        assert again is not None and again.status == "ready"
        assert db.query(ToolPlanEvent).filter(ToolPlanEvent.plan_id == legacy_id).count() == 0
    finally:
        db.query(ToolPlan).filter(ToolPlan.id == legacy_id).delete()
        db.commit()


def test_reject_plan_unknown_id_still_plain_not_found(db):
    """真不存在的 id 仍返回朴素错误（不臆造 legacy 归属）。"""
    result = approval_tools.approval_reject_plan(
        {"plan_id": "no-such-plan-id-0000000000000000"}, _ctx(), db,
    )
    assert result == {"ok": False, "error": "执行计划不存在", "plan_id": "no-such-plan-id-0000000000000000"}
