"""建单期 targets 闸门（2026-11-16 探针 6a2c739b）。

缺陷：FILE_UPLOAD 在「步骤顶层 / action_parameters / 计划级」三处都没有 targets 时，
prepare_plan 仍以 targets=[] 建单成功，直到执行期才报「文件上传操作需要至少一个目标服务器」，
此时前序 MATRIX_PULL 已经把附件拉进来了，房间只看到一个 PARTIAL_FAILED。
闸门要求：解析不出 targets 的步骤必须在建单阶段就被拒绝，且错误信息能指导 agent 补参数。
"""
import hashlib
import uuid

import pytest
from fastapi import HTTPException

from app.db.base import SessionLocal, Base, engine
from app.db.migrations.runner import run_schema_migrations

_RUN_ID = uuid.uuid4().hex[:8]

ROUTING_SYSTEMS = [{
    "name": "crypto-trader",
    "message_routing": {
        "enabled": True,
        "aliases": ["量化"],
        "keywords": ["crypto deploy"],
        "priority": 100,
        "approvers": ["@admin:matrix.org"],
    },
    "services": [],
}]


@pytest.fixture(scope="module")
def db():
    from app.services.tool_registry import register_builtin_tools

    register_builtin_tools()
    Base.metadata.create_all(engine)
    run_schema_migrations(engine)
    session = SessionLocal()
    yield session
    session.rollback()
    session.close()


@pytest.fixture(autouse=True)
def _routing_test_config(monkeypatch):
    monkeypatch.setattr(
        "app.services.qclaw_routing.QCLAW_APPROVAL_SIGNING_KEY",
        "qclaw-plan-test-key-0123456789abcdef",
    )
    monkeypatch.setattr(
        "app.services.tool_adapters.approval_tools.get_all_systems",
        lambda: {item["name"]: {k: v for k, v in item.items() if k != "name"} for item in ROUTING_SYSTEMS},
    )


def _room(suffix: str) -> str:
    return f"!room-{_RUN_ID}-{suffix}:matrix.org"


def _event(suffix: str) -> str:
    return f"$evt-{_RUN_ID}-{suffix}:matrix.org"


def _ctx(bound_room_ids=None):
    from app.services.tool_context import ToolContext
    from app.services.tool_token import resolve_channel_bindings

    return ToolContext(
        auth_type="tool_token",
        token_name="test-token",
        token_owner="test",
        allow_write=True,
        channel_bindings=resolve_channel_bindings(legacy=bound_room_ids or []),
    )


def _signed_prepare_args(raw: dict) -> dict:
    from app.services.message_context import MessageContext
    from app.services.qclaw_routing import compute_routing_revision, issue_ticket

    args = dict(raw)
    room_id = args.pop("room_id")
    event_id = args.pop("request_event_id")
    content_sha256 = args.pop("content_sha256")
    context = MessageContext(
        channel="matrix",
        channel_account_id="default",
        conversation_id=room_id,
        message_id=event_id,
        sender_id="@requester:matrix.org",
        content_sha256=content_sha256,
    )
    ticket = issue_ticket(
        context,
        args["system_name"],
        args.get("service_name"),
        compute_routing_revision(ROUTING_SYSTEMS),
    )
    args["message_context"] = context.to_dict()
    args["routing_ticket"] = ticket.ticket
    return args


def _prepare(db, suffix, steps, targets=None):
    from app.services.tool_adapters.approval_tools import approval_prepare_plan

    room_id = _room(suffix)
    event_id = _event(suffix)
    text = f"crypto deploy {suffix}"
    return approval_prepare_plan(
        args=_signed_prepare_args({
            "room_id": room_id,
            "request_event_id": event_id,
            "content_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "system_name": "crypto-trader",
            "environment": "test",
            "targets": targets if targets is not None else [],
            "steps": steps,
            "policy": {"continue_on_error": False, "max_retries": 0},
            "ai_reason": "测试建单闸门",
        }),
        ctx=_ctx(bound_room_ids=[room_id]),
        db=db,
    )


def test_require_step_targets_rejects_file_upload_without_targets():
    """三处都没有 targets 时 helper 直接抛 400，且点名步骤。"""
    from app.services.tool_adapters.approval_tools import _require_step_targets

    steps = [{
        "step_key": "uploadweb-1116",
        "action_type": "FILE_UPLOAD",
        "parameters": {"action_parameters": {"package_name": "pkg.tar.gz"}},
        "dependencies": [],
    }]
    with pytest.raises(HTTPException) as ei:
        _require_step_targets(steps, [])
    assert ei.value.status_code == 400
    detail = str(ei.value.detail)
    assert "uploadweb-1116" in detail
    assert "FILE_UPLOAD" in detail
    assert "action_parameters" in detail  # 指导语：不要只写在 action_parameters 里


def test_require_step_targets_accepts_plan_level_targets():
    from app.services.tool_adapters.approval_tools import _require_step_targets

    steps = [{
        "step_key": "upload",
        "action_type": "FILE_UPLOAD",
        "parameters": {"action_parameters": {"package_name": "pkg.tar.gz"}},
        "dependencies": [],
    }]
    _require_step_targets(steps, ["47.84.58.154-量化测试"])  # 不抛


def test_require_step_targets_ignores_pull_and_cleanup():
    """MATRIX_PULL / PACKAGE_CLEANUP 不需要 targets，不该被闸门拦。"""
    from app.services.tool_adapters.approval_tools import _require_step_targets

    steps = [
        {"step_key": "pull", "action_type": "MATRIX_PULL", "parameters": {}, "dependencies": []},
        {"step_key": "cleanup", "action_type": "PACKAGE_CLEANUP", "parameters": {}, "dependencies": ["pull"]},
    ]
    _require_step_targets(steps, [])


def test_require_step_targets_reports_every_offender():
    from app.services.tool_adapters.approval_tools import _require_step_targets

    steps = [
        {"step_key": "upload", "action_type": "FILE_UPLOAD", "parameters": {}, "dependencies": []},
        {"step_key": "restart", "action_type": "SERVICE_CONTROL", "parameters": {}, "dependencies": []},
    ]
    with pytest.raises(HTTPException) as ei:
        _require_step_targets(steps, [])
    detail = str(ei.value.detail)
    assert "upload" in detail and "restart" in detail


def test_prepare_plan_refuses_empty_targets(db):
    """端到端：真实事故形状建单必须被拒，且库里不落计划。"""
    from app.db.models import ExecutionPlan

    room = _room("gate-e2e")
    steps = [
        {
            "step_key": "pullweb",
            "action_type": "MATRIX_PULL",
            "parameters": {"filename": "crypto-trader-web.tar.gz"},
            "dependencies": [],
        },
        {
            "step_key": "uploadweb",
            "action_type": "FILE_UPLOAD",
            "parameters": {
                "action_parameters": {
                    "package_name": "crypto-trader-web.tar.gz",
                    "remote_path": "/data/web/crypto-trader-web.tar.gz",
                    "overwrite": True,
                    "confirm_path": "/data/web/crypto-trader-web.tar.gz",
                    "defer_package_from_dependency": True,
                }
            },
            "dependencies": ["pullweb"],
        },
    ]
    with pytest.raises(HTTPException) as ei:
        _prepare(db, "gate-e2e", steps, targets=[])
    assert ei.value.status_code == 400
    assert "uploadweb" in str(ei.value.detail)
    db.rollback()
    assert db.query(ExecutionPlan).filter(ExecutionPlan.room_id == room).count() == 0


def test_prepare_plan_accepts_nested_targets(db):
    """同样形状但 targets 写在 action_parameters 里 → 建单成功（自动上提）。"""
    steps = [
        {
            "step_key": "pullweb2",
            "action_type": "MATRIX_PULL",
            "parameters": {"filename": "crypto-trader-web.tar.gz"},
            "dependencies": [],
        },
        {
            "step_key": "uploadweb2",
            "action_type": "FILE_UPLOAD",
            "parameters": {
                "action_parameters": {
                    "package_name": "crypto-trader-web.tar.gz",
                    "remote_path": "/data/web/crypto-trader-web.tar.gz",
                    "overwrite": True,
                    "confirm_path": "/data/web/crypto-trader-web.tar.gz",
                    "defer_package_from_dependency": True,
                    "targets": ["47.84.58.154-量化测试"],
                }
            },
            "dependencies": ["pullweb2"],
        },
    ]
    result = _prepare(db, "gate-nested", steps, targets=[])
    assert result["status"] == "PENDING_APPROVAL"
