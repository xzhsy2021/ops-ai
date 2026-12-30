"""Registry and policy contracts for the kernel tools."""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.services import tool_policy
from app.services.tool_context import ToolContext
from app.services.tool_registry import DAILY_OPS_TOOL_NAMES, ensure_builtin_registered, registry


def test_kernel_tools_are_registered_with_expected_policy_metadata():
    ensure_builtin_registered()
    for name in ("ops.kernel.assess_servers", "ops.kernel.list_exceptions", "ops.kernel.list_events"):
        tool = registry.get(name)
        assert tool.category == "server_read"
        assert tool.risk == "low"
        assert not tool.write
        assert not tool.requires_human_approval
        assert set(tool.scopes) == {"ops:read", "server:read"}
    prepare = registry.get("ops.approval.prepare_kernel_action")
    assert prepare.category == "approval_prepare"
    assert prepare.requires_human_approval is True
    assert not prepare.write
    assert prepare.scopes == ["ops:read"]
    schema = prepare.input_schema
    assert "action_type" in schema["required"] and "targets" in schema["required"]
    enum = schema["properties"]["action_type"]["enum"]
    assert set(enum) == {"TLS_MITIGATE", "KERNEL_INSTALL", "HOST_REBOOT", "KERNEL_VERIFY", "KERNEL_ROLLBACK", "MITIGATION_REMOVE", "KERNEL_EXCEPTION"}


def test_ro_kernel_tools_are_in_daily_ops_and_writable_one_is_not():
    assert "ops.kernel.assess_servers" in DAILY_OPS_TOOL_NAMES
    assert "ops.kernel.list_exceptions" in DAILY_OPS_TOOL_NAMES
    assert "ops.approval.prepare_kernel_action" not in DAILY_OPS_TOOL_NAMES
    assert len(DAILY_OPS_TOOL_NAMES) <= 80


def test_tool_token_can_prepare_kernel_approval_but_read_only_tool_is_checked():
    from app.db.base import SessionLocal
    ensure_builtin_registered()
    db = SessionLocal()
    try:
        tok = ToolContext(auth_type="tool_token", scopes=["ops:read"], token_name="t", token_owner="test")
        prepare = registry.get("ops.approval.prepare_kernel_action")
        # approval_prepare is the ONLY path for a tool token to reach kernel changes; it only creates a ticket.
        tool_policy.enforce_tool_policy(prepare, {}, tok, db)
        assess = registry.get("ops.kernel.assess_servers")
        with pytest.raises(HTTPException):
            tool_policy.enforce_tool_policy(assess, {}, tok, db)
        ok = ToolContext(auth_type="tool_token", scopes=["ops:read", "server:read"], token_name="t", token_owner="test")
        tool_policy.enforce_tool_policy(assess, {}, ok, db)
    finally:
        db.close()


def test_kernel_actions_cannot_be_dispatched_by_generic_exec_policy(db=None):
    # HOST_REBOOT is not an exec template and must never be reachable through ops.exec_remote.
    from app.services.exec_command_policy import assert_exec_command, ExecCommandRejected
    for command in ("reboot", "systemctl reboot", "shutdown -r now", "modprobe -r tls"):
        with pytest.raises(ExecCommandRejected):
            assert_exec_command(command)
