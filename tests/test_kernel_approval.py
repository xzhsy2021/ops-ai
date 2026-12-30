"""Integration tests for Dirty Wrap kernel remediation approval and plan execution.

Covers: prepare_kernel_action freezing/independent-approver enforcement, real
ActionApprovalService / ExecutionPlanService consumption, ApprovalExecutor
kernel dispatch against a fake SSH host, and PlanExecutor stop-on-failure.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from app.db.base import Base, SessionLocal, engine
from app.db.migrations.runner import run_schema_migrations
from app.db.models import AiActionApproval, ExecutionPlan, KernelBaseline, KernelException, KernelRemediationEvent, SystemEnvironment
from app.services.message_context import MessageContext
from app.services.qclaw_routing import compute_routing_revision, issue_ticket
from app.services.tool_adapters import approval_tools

ALLOWED_ROOM = "!ops-kernel:example.org"
SYSTEM = "crypto-trader"
APPROVER = "@approver:example.org"
REQUESTER = "@requester:example.org"
_RUN_ID = uuid.uuid4().hex[:8]


@pytest.fixture(autouse=True)
def _strong_signing_key(monkeypatch):
    monkeypatch.setattr("app.services.qclaw_routing.QCLAW_APPROVAL_SIGNING_KEY", "kernel-test-key-0123456789abcdef")


@pytest.fixture(autouse=True)
def _system_config(monkeypatch):
    config = {
        SYSTEM: {
            "name": SYSTEM,
            "message_routing": {
                "enabled": True, "aliases": [], "keywords": [], "priority": 0,
                "approvers": [{"channel": "matrix", "channel_account_id": "default", "sender_id": APPROVER}],
                "rooms": [{"channel": "matrix", "channel_account_id": "default", "conversation_id": ALLOWED_ROOM}],
            },
            "services": [],
        }
    }
    monkeypatch.setattr(approval_tools, "get_all_systems", lambda: config)


@pytest.fixture(scope="module")
def db():
    Base.metadata.create_all(engine)
    run_schema_migrations(engine)
    session = SessionLocal()
    yield session
    session.rollback()
    session.close()


@pytest.fixture(autouse=True)
def _fake_server_assets(db):
    """Register the test targets as real Server rows so env validation and resolve_server agree."""
    from app.db.models import Server
    for idx, name in enumerate(("s1", "s2", "s3")):
        if db.query(Server).filter(Server.name == name).first() is None:
            db.add(Server(name=name, host=f"192.0.2.{10 + idx}", port=22, user="root", status="online", metadata_json={"enabled": True}))
    db.commit()
    yield


def _context(sender: str = REQUESTER, suffix: str = "req") -> MessageContext:
    return MessageContext(
        channel="matrix", channel_account_id="default", conversation_id=ALLOWED_ROOM,
        message_id=f"$evt-{_RUN_ID}-{suffix}", sender_id=sender, content_sha256="c" * 64,
    )


def _ticket(context: MessageContext, service_name: str | None = None) -> str:
    return issue_ticket(context, SYSTEM, service_name, compute_routing_revision(approval_tools._routing_systems())).ticket


def _prepare_args(context: MessageContext, action_type: str = "TLS_MITIGATE", **overrides) -> dict:
    args = {
        "message_context": context.to_dict(),
        "routing_ticket": _ticket(context),
        "system_name": SYSTEM,
        "environment": "test",
        "targets": ["s1"],
        "action_type": action_type,
        "parameters": {},
    }
    args.update(overrides)
    return args


def _approver_context(suffix: str = "approve") -> MessageContext:
    return _context(APPROVER, suffix)


BOOKWORM = 'PRETTY_NAME="Debian GNU/Linux 12 (bookworm)"\nVERSION_CODENAME=bookworm\nARCHITECTURE=amd64'


def _evidence(state: dict) -> str:
    version = state.get("version", "6.1.148-1")
    kernel = state.get("kernel", "6.1.0-39-amd64")
    conf = "install tls /bin/false\n" if state.get("mitigation_effective") else "@@MISSING"
    return (
        "@@FILE /etc/os-release\n" + BOOKWORM + "\n"
        "@@FILE /proc/sys/kernel/osrelease\n" + kernel + "\n"
        "@@FILE /proc/version\nLinux version " + kernel + " Debian " + version + "\n"
        "@@FILE /proc/modules\n" + state.get("modules", "") + "\n"
        "@@FILE /etc/modprobe.d/dirtywrap.conf\n" + conf + "\n"
        "@@DPKG\nlinux-image-" + kernel + "\t" + version + "\tinstall ok installed\n"
        "@@APT\n"
        "@@BOOT\nvmlinuz-" + kernel + "\n"
    )


class FakeSSH:
    """Minimal fake for read-only evidence and the TLS mitigation path."""

    def __init__(self, state: dict):
        self.state = state
        self.calls: list[str] = []

    def exec(self, command, timeout=30, on_output=None):
        self.calls.append(command)
        st = self.state
        if "@@FILE /etc/os-release" in command:
            return 0, _evidence(st), ""
        if command.strip() == "cat /proc/modules":
            return 0, st.get("modules", ""), ""
        if "grub.cfg" in command:
            return 0, st.get("grub", ""), ""
        if "install -d -m 0755 /etc/modprobe.d" in command:
            st["mitigation_effective"] = True
            return 0, "", ""
        if "grep -qxF" in command and "echo OK" in command:
            return 0, ("OK" if st.get("mitigation_effective") else "MISSING"), ""
        if "if [ -e /etc/modprobe.d/dirtywrap.conf ]" in command:
            return 0, ("install tls /bin/false\n" if st.get("mitigation_effective") else "@@MISSING"), ""
        if "modprobe -r tls" in command:
            st["modules"] = ""
            return 0, "", ""
        return 0, "", ""

    def close(self):
        pass


# ── prepare_kernel_action guards ─────────────────────────────────────────
def test_prepare_kernel_action_rejects_requester_as_sole_approver(db):
    context = _context(suffix="sole")
    # approval_tools._lookup_approvers returns the configured approver; make it the requester instead.
    from app.services.tool_adapters import approval_tools as at
    original = at.get_all_systems
    at.get_all_systems = lambda: {SYSTEM: {"name": SYSTEM, "message_routing": {"enabled": True, "approvers": [
        {"channel": "matrix", "channel_account_id": "default", "sender_id": REQUESTER}], "rooms": [
        {"channel": "matrix", "channel_account_id": "default", "conversation_id": ALLOWED_ROOM}]}, "services": []}}
    try:
        with pytest.raises(HTTPException) as exc:
            approval_tools.approval_prepare_kernel_action(_prepare_args(context), None, db)
        assert exc.value.status_code == 403
        assert "独立审批人" in str(exc.value.detail)
    finally:
        at.get_all_systems = original


def test_prepare_kernel_action_freezes_parameters_and_excludes_requester(db, monkeypatch):
    saved: dict = {}

    class FakeApproval:
        id = "approval-kernel-1"
        status = "PENDING_APPROVAL"
        action_digest = "digest"
        expires_at = None

    class FakeService:
        def __init__(self, db):
            pass

        def prepare(self, **kwargs):
            saved.update(kwargs)
            return FakeApproval(), "批准短语"

    monkeypatch.setattr(approval_tools, "ActionApprovalService", FakeService)
    monkeypatch.setattr(approval_tools, "_lookup_approvers", lambda *a, **k: [REQUESTER, APPROVER])
    monkeypatch.setattr(approval_tools, "resolve_server", lambda key, db=None: {"name": str(key)})

    context = _context(suffix="freeze")
    result = approval_tools.approval_prepare_kernel_action(
        _prepare_args(context, action_type="KERNEL_INSTALL", parameters={"packages": ["linux-image-amd64"], "bogus": "drop"}),
        None, db)

    assert saved["action_type"] == "KERNEL_INSTALL"
    assert saved["targets"] == ["s1"]
    assert saved["action_parameters"] == {"cve_id": "CVE-2026-145930", "packages": ["linux-image-amd64"], "targets": ["s1"], "allow_dkms_rebuild": False}
    # requester identity must not be in authorized_identities
    assert [i["sender_id"] for i in saved["authorized_identities"]] == [APPROVER]
    assert result["action_type"] == "KERNEL_INSTALL"
    assert result["parameters"] == {"cve_id": "CVE-2026-145930", "packages": ["linux-image-amd64"], "allow_dkms_rebuild": False}
    assert result["short_code"] == "批准短语"
    assert "内核修复（CVE-2026-145930）" in result["reply_template"]
    assert "6.1.195-1" in result["reply_template"] and "6.12.122-1" in result["reply_template"]
    assert APPROVER in result["reply_template"]


def test_prepare_kernel_action_rejects_disallowed_package_and_multi_host_reboot(db):
    context = _context(suffix="badpkg")
    with pytest.raises(HTTPException) as exc:
        approval_tools.approval_prepare_kernel_action(
            _prepare_args(context, action_type="KERNEL_INSTALL", parameters={"packages": ["curl"]}), None, db)
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException) as exc:
        approval_tools.approval_prepare_kernel_action(
            _prepare_args(context, action_type="HOST_REBOOT", targets=["s1", "s2"]), None, db)
    assert exc.value.status_code == 400
    assert "单台" in str(exc.value.detail)


# ── real approval chain + executor ───────────────────────────────────────
def test_kernel_approval_blocks_self_approval_and_executes_mitigation(db, monkeypatch):
    context = _context(suffix="execute-mitigate")
    prepared = approval_tools.approval_prepare_kernel_action(_prepare_args(context), None, db)
    approval_id = prepared["approval_id"]

    service = approval_tools.ActionApprovalService(db)
    # requester cannot consume kernel approvals even if somehow authorized
    assert service.consume(approval_id, prepared["short_code"], approval_context=context) is None
    assert "独立审批人" in service.last_consume_error

    approved = service.consume(approval_id, prepared["short_code"], approval_context=_approver_context("approve-mitigate"))
    assert approved is not None and approved.status == "EXECUTING"
    approval = db.query(AiActionApproval).filter(AiActionApproval.id == approval_id).one()
    assert approval.approved_by == f"matrix:default:{APPROVER}"

    state = {"modules": "tls 135168 0 - Live 0x0\n"}
    ssh = FakeSSH(state)
    monkeypatch.setattr("app.services.tool_adapters.server_tools._connect", lambda name: (ssh, {"name": name}))

    from app.services.approval_executor import ApprovalExecutor
    finished = ApprovalExecutor(db).execute(approval_id)
    assert finished.status == "SUCCEEDED", finished.failure_reason
    detail = finished.execution_result
    assert detail["action"] == "TLS_MITIGATE"
    assert detail["success_count"] == 1 and detail["fail_count"] == 0
    first = detail["results"][0]
    assert first["ok"] is True
    assert first["status"] == "MITIGATED"
    assert first["mitigation_effective"] is True
    assert first["tls_loaded"] is True and first["tls_unloaded"] is True
    assert first["requires_reboot"] is False

    baseline = db.query(KernelBaseline).filter(KernelBaseline.server_name == "s1").one()
    assert baseline.old_kernel == "6.1.0-39-amd64"
    events = db.query(KernelRemediationEvent).filter(KernelRemediationEvent.approval_id == approval_id).all()
    assert any(e.action_type == "TLS_MITIGATE" and e.status == "MITIGATED" for e in events)


def test_kernel_approval_with_temporary_grant_is_rejected_at_consume(db):
    context = _context(suffix="grant")
    prepared = approval_tools.approval_prepare_kernel_action(_prepare_args(context, action_type="KERNEL_VERIFY"), None, db)
    approval = db.query(AiActionApproval).filter(AiActionApproval.id == prepared["approval_id"]).one()
    approval.temporary_grant_id = "grant-forged"
    db.commit()
    service = approval_tools.ActionApprovalService(db)
    assert service.consume(prepared["approval_id"], prepared["short_code"], approval_context=_approver_context("grant-consume")) is None
    assert "临时自审批" in service.last_consume_error


# ── execution plan integration ───────────────────────────────────────────
def _plan_args(context: MessageContext, steps: list[dict], **overrides) -> dict:
    args = {
        "message_context": context.to_dict(),
        "routing_ticket": _ticket(context, "api"),
        "system_name": SYSTEM,
        "service_name": "api",
        "environment": "test",
        "targets": ["s1"],
        "steps": steps,
        "policy": {"continue_on_error": False, "max_retries": 0},
        "risk_level": "high",
        "ai_reason": "kernel integration test",
    }
    args.update(overrides)
    return args


def test_prepare_plan_kernel_freezes_steps_and_merges_targets(db):
    context = _context(suffix="plan-freeze")
    steps = [
        {"step_key": "mitigate", "action_type": "TLS_MITIGATE", "parameters": {"targets": ["s1"]}, "dependencies": []},
        {"step_key": "install", "action_type": "KERNEL_INSTALL", "parameters": {"action_parameters": {"packages": ["linux-image-amd64"]}, "targets": ["s1"]}, "dependencies": ["mitigate"]},
    ]
    result = approval_tools.approval_prepare_plan(_plan_args(context, steps), None, db)
    plan = db.query(ExecutionPlan).filter(ExecutionPlan.id == result["plan_id"]).one()
    assert plan.temporary_grant_id is None
    by_key = {s.step_key: s for s in plan.steps}
    assert by_key["mitigate"].parameters == {"cve_id": "CVE-2026-145930", "unload_if_unused": True, "targets": ["s1"]}
    assert by_key["install"].parameters["packages"] == ["linux-image-amd64"]
    assert by_key["install"].parameters["cve_id"] == "CVE-2026-145930"
    assert plan.targets == ["s1"]
    # requester cannot consume the kernel plan
    from app.services.execution_plan import ExecutionPlanService
    svc = ExecutionPlanService(db)
    assert svc.consume(plan.id, result["short_code"], approval_context=context) is None
    assert "独立审批人" in svc.last_consume_error
    assert svc.consume(plan.id, result["short_code"], approval_context=_approver_context("plan-approve-freeze")) is not None


def test_kernel_plan_rejects_temporary_grant_flags(db):
    context = _context(suffix="plan-grant")
    steps = [{"step_key": "mitigate", "action_type": "TLS_MITIGATE", "parameters": {"targets": ["s1"]}}]
    for flag in ({"temporary_grant_id": "temporary-123"}, {"grant_self_approval": True}):
        with pytest.raises(HTTPException) as exc:
            approval_tools.approval_prepare_plan(_plan_args(context, steps, **flag), None, db)
        assert exc.value.status_code == 400
        assert "独立审批人" in str(exc.value.detail)


def test_kernel_plan_verify_success_against_fixed_running_host(db, monkeypatch):
    context = _context(suffix="plan-verify-ok")
    steps = [
        {"step_key": "verify", "action_type": "KERNEL_VERIFY", "parameters": {"targets": ["s1"], "require_mitigation": True}, "dependencies": []},
    ]
    result = approval_tools.approval_prepare_plan(_plan_args(context, steps), None, db)
    from app.services.execution_plan import ExecutionPlanService
    svc = ExecutionPlanService(db)
    assert svc.consume(result["plan_id"], result["short_code"], approval_context=_approver_context("plan-verify-approve")) is not None

    state = {"version": "6.1.195-1", "kernel": "6.1.0-54-amd64", "mitigation_effective": True}
    ssh = FakeSSH(state)
    monkeypatch.setattr("app.services.tool_adapters.server_tools._connect", lambda name: (ssh, {"name": name}))
    from app.services.plan_executor import PlanExecutor
    plan = PlanExecutor(db).execute(result["plan_id"])
    assert plan.status == "SUCCEEDED", [s.error_message for s in plan.steps]
    step = plan.steps[0]
    assert step.result["status"] == "VERIFIED"
    assert step.result["results"][0]["running_source_version"] == "6.1.195-1"


def test_kernel_plan_stops_when_verify_fails_after_mitigation(db, monkeypatch):
    context = _context(suffix="plan-verify-fail")
    steps = [
        {"step_key": "mitigate", "action_type": "TLS_MITIGATE", "parameters": {"targets": ["s1"]}, "dependencies": []},
        {"step_key": "verify", "action_type": "KERNEL_VERIFY", "parameters": {"targets": ["s1"], "require_mitigation": True}, "dependencies": ["mitigate"]},
        {"step_key": "reboot", "action_type": "HOST_REBOOT", "parameters": {"targets": ["s1"], "drain_confirmed_by": "oncall"}, "dependencies": ["verify"]},
    ]
    result = approval_tools.approval_prepare_plan(_plan_args(context, steps), None, db)
    from app.services.execution_plan import ExecutionPlanService
    svc = ExecutionPlanService(db)
    assert svc.consume(result["plan_id"], result["short_code"], approval_context=_approver_context("plan-verify-fail-approve")) is not None

    state = {"modules": "tls 135168 0 - Live 0x0\n"}
    ssh = FakeSSH(state)
    monkeypatch.setattr("app.services.tool_adapters.server_tools._connect", lambda name: (ssh, {"name": name}))
    from app.services.plan_executor import PlanExecutor
    plan = PlanExecutor(db).execute(result["plan_id"])
    assert plan.status == "PARTIAL_FAILED"
    by_key = {s.step_key: s for s in plan.steps}
    assert by_key["mitigate"].status == "SUCCEEDED"
    assert by_key["verify"].status == "FAILED"
    assert by_key["reboot"].status == "PENDING"
    assert "VULNERABLE" in by_key["verify"].error_message or "未全部成功" in by_key["verify"].error_message
    # HOST_REBOOT must never have been attempted after the verification failure
    assert not any("reboot" in c for c in ssh.calls)
    events = db.query(KernelRemediationEvent).filter(KernelRemediationEvent.plan_id == plan.id).all()
    assert {e.action_type for e in events} == {"TLS_MITIGATE", "KERNEL_VERIFY"}


def test_kernel_exception_action_records_ledger_and_expires(db, monkeypatch):
    context = _context(suffix="exception")
    due = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
    prepared = approval_tools.approval_prepare_kernel_action(
        _prepare_args(context, action_type="KERNEL_EXCEPTION", targets=["s3"], parameters={
            "owner": "security@example.org", "compensating_control": "tls module unloaded and watched",
            "reason": "legacy business dependency", "due_at": due}), None, db)
    from app.services.action_approval import ActionApprovalService
    svc = ActionApprovalService(db)
    assert svc.consume(prepared["approval_id"], prepared["short_code"], approval_context=_approver_context("exception-approve")) is not None
    from app.services.approval_executor import ApprovalExecutor
    finished = ApprovalExecutor(db).execute(prepared["approval_id"])
    assert finished.status == "SUCCEEDED", finished.failure_reason
    assert finished.execution_result["status"] == "EXCEPTION_ACCEPTED"
    row = db.query(KernelException).filter(KernelException.server_name == "s3").one()
    assert row.status == "ACTIVE" and row.owner == "security@example.org"
    assert row.approved_by == f"matrix:default:{APPROVER}"

    from app.services.kernel_security import Assessment, apply_exception, expire_kernel_exceptions
    a = Assessment(server="s3", status="VULNERABLE", risk="P1")
    apply_exception(db, a)
    assert a.exception_status == "ACTIVE"
    assert a.requires_action is False
    row.due_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=1)
    db.commit()
    assert expire_kernel_exceptions(db) >= 1
    db.refresh(row)
    assert row.status == "EXPIRED"
    a2 = Assessment(server="s3", status="VULNERABLE", risk="P1")
    apply_exception(db, a2)
    assert a2.exception_status == ""
    assert a2.requires_action is True

    # read-only exception listing tool expires due rows and reports them
    from app.services.tool_adapters.kernel_tools import kernel_list_exceptions
    listed = kernel_list_exceptions({"server_name": "s3"}, None, db)
    assert listed["total"] >= 1
    assert listed["items"][0]["status"] == "EXPIRED"


def test_kernel_tools_assess_servers_is_read_only_and_sorted(db, monkeypatch):
    from app.maintenance import server_assets
    monkeypatch.setattr(server_assets, "list_server_assets", lambda db: [
        {"name": "kernel-a", "enabled": True, "status": "online"},
    ])
    state = {"modules": "tls 135168 0 - Live 0x0\n"}
    ssh = FakeSSH(state)
    monkeypatch.setattr("app.services.tool_adapters.server_tools._connect", lambda name: (ssh, {"name": name}))
    from app.services.tool_adapters.kernel_tools import kernel_assess_servers
    result = kernel_assess_servers({}, None, db)
    assert result["cve_id"] == "CVE-2026-145930"
    assert result["summary"]["total"] == 1
    item = result["items"][0]
    assert item["server"] == "kernel-a"
    assert item["status"] == "VULNERABLE"
    assert item["risk"] == "P0"
    assert item["requires_action"] is True
    # no state-changing command was issued
    assert all("apt-get install" not in c and "modprobe -r" not in c and "reboot" not in c for c in ssh.calls)

# ── fail-fast policy enforced for kernel plans ───────────────────────────
def test_kernel_plan_rejects_continue_on_error_and_forces_no_retry(db):
    context = _context(suffix="failfast")
    steps = [{"step_key": "mitigate", "action_type": "TLS_MITIGATE", "parameters": {"targets": ["s1"]}}]
    with pytest.raises(HTTPException) as exc:
        approval_tools.approval_prepare_plan(_plan_args(context, steps, policy={"continue_on_error": True, "max_retries": 3}), None, db)
    assert exc.value.status_code == 400
    assert "失败即停" in str(exc.value.detail)
    result = approval_tools.approval_prepare_plan(_plan_args(context, steps, policy={"max_retries": 5}), None, db)
    plan = db.query(ExecutionPlan).filter(ExecutionPlan.id == result["plan_id"]).one()
    assert plan.policy["continue_on_error"] is False
    assert plan.policy["max_retries"] == 0
    assert "失败即停" in result["reply_template"]


def test_plan_executor_forces_fail_fast_even_if_policy_was_tampered(db, monkeypatch):
    context = _context(suffix="failfast-exec")
    steps = [
        {"step_key": "verify", "action_type": "KERNEL_VERIFY", "parameters": {"targets": ["s1"]}, "dependencies": []},
        {"step_key": "mitigate", "action_type": "TLS_MITIGATE", "parameters": {"targets": ["s1"]}, "dependencies": []},
    ]
    result = approval_tools.approval_prepare_plan(_plan_args(context, steps), None, db)
    from app.services.execution_plan import ExecutionPlanService
    assert ExecutionPlanService(db).consume(result["plan_id"], result["short_code"], approval_context=_approver_context("failfast-exec-approve")) is not None
    plan = db.query(ExecutionPlan).filter(ExecutionPlan.id == result["plan_id"]).one()
    plan.policy = {"continue_on_error": True, "max_retries": 5}
    db.commit()
    ssh = FakeSSH({})
    monkeypatch.setattr("app.services.tool_adapters.server_tools._connect", lambda name: (ssh, {"name": name}))
    from app.services.plan_executor import PlanExecutor
    done = PlanExecutor(db).execute(result["plan_id"])
    by_key = {s.step_key: s for s in done.steps}
    assert by_key["verify"].status == "FAILED"
    assert by_key["mitigate"].status == "PENDING"
    assert done.policy["continue_on_error"] is False
    assert not any("install -d" in c for c in ssh.calls)


def test_prepare_kernel_action_requires_drain_confirmation_for_reboot(db):
    context = _context(suffix="drain")
    with pytest.raises(HTTPException) as exc:
        approval_tools.approval_prepare_kernel_action(_prepare_args(context, action_type="HOST_REBOOT", parameters={}), None, db)
    assert exc.value.status_code == 400 and "drain_confirmed_by" in str(exc.value.detail)


def test_prepare_kernel_action_accepts_mitigation_remove(db, monkeypatch):
    saved: dict = {}

    class FakeApproval:
        id = "approval-kernel-rm"
        status = "PENDING_APPROVAL"
        action_digest = "digest"
        expires_at = None

    class FakeService:
        def __init__(self, db):
            pass

        def prepare(self, **kwargs):
            saved.update(kwargs)
            return FakeApproval(), "批准短语-rm"

    monkeypatch.setattr(approval_tools, "ActionApprovalService", FakeService)
    monkeypatch.setattr(approval_tools, "_lookup_approvers", lambda *a, **k: [REQUESTER, APPROVER])
    monkeypatch.setattr(approval_tools, "resolve_server", lambda key, db=None: {"name": str(key)})
    context = _context(suffix="remove")
    result = approval_tools.approval_prepare_kernel_action(_prepare_args(context, action_type="MITIGATION_REMOVE"), None, db)
    assert saved["action_type"] == "MITIGATION_REMOVE"
    assert result["parameters"] == {"cve_id": "CVE-2026-145930"}
    assert "移除TLS缓解" in result["reply_template"] or "MITIGATION_REMOVE" in result["reply_template"]


def test_kernel_plan_accepts_mitigation_remove_and_promotes_targets(db, monkeypatch):
    """MITIGATION_REMOVE must be a first-class plan step: targets promoted and
    a readable verb/label in the approval receipt (not the raw action_type)."""
    context = _context(suffix="plan-remove")
    steps = [{"step_key": "remove", "action_type": "MITIGATION_REMOVE",
              "parameters": {"targets": ["s1"]}}]
    result = approval_tools.approval_prepare_plan(_plan_args(context, steps), None, db)
    plan = db.query(ExecutionPlan).filter(ExecutionPlan.id == result["plan_id"]).one()
    step = plan.steps[0]
    assert step.action_type == "MITIGATION_REMOVE"
    assert step.parameters["targets"] == ["s1"]
    assert step.parameters["cve_id"] == "CVE-2026-145930"
    assert "移除TLS缓解" in result["reply_template"]


def test_kernel_plan_rejects_mitigation_remove_without_targets(db):
    context = _context(suffix="plan-remove-no-targets")
    steps = [{"step_key": "remove", "action_type": "MITIGATION_REMOVE", "parameters": {}}]
    with pytest.raises(HTTPException) as exc:
        approval_tools.approval_prepare_plan(
            _plan_args(context, steps, targets=[]), None, db)
    assert exc.value.status_code == 400
    assert "移除TLS缓解" in str(exc.value.detail)


def test_runbook_single_host_plan_template_is_accepted(db):
    """The §10.3 report template (targets inside step parameters, nested window
    parameters, no explicit step_key) must be accepted and frozen verbatim."""
    from datetime import datetime, timedelta, timezone
    context = _context(suffix="runbook-template")
    now = datetime.now(timezone.utc)
    not_before = (now - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    not_after = (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    steps = [
        {"step_key": "install", "action_type": "KERNEL_INSTALL", "targets": ["s1"], "dependencies": [],
         "parameters": {"packages": ["linux-image-amd64", "linux-headers-amd64"],
                        "not_before": not_before, "not_after": not_after}},
        {"step_key": "reboot", "action_type": "HOST_REBOOT", "targets": ["s1"], "dependencies": ["install"],
         "parameters": {"drain_confirmed_by": "oncall", "reboot_timeout_seconds": 600,
                        "not_before": not_before, "not_after": not_after}},
        {"step_key": "verify", "action_type": "KERNEL_VERIFY", "targets": ["s1"], "parameters": {}, "dependencies": ["reboot"]},
    ]
    result = approval_tools.approval_prepare_plan(_plan_args(context, steps), None, db)
    plan = db.query(ExecutionPlan).filter(ExecutionPlan.id == result["plan_id"]).one()
    assert [s.action_type for s in plan.steps] == ["KERNEL_INSTALL", "HOST_REBOOT", "KERNEL_VERIFY"]
    install, reboot, verify = plan.steps
    assert install.parameters["targets"] == ["s1"]
    assert install.parameters["packages"] == ["linux-image-amd64", "linux-headers-amd64"]
    assert install.parameters["allow_dkms_rebuild"] is False
    assert install.parameters["not_before"].endswith("Z") and install.parameters["not_after"].endswith("Z")
    assert reboot.parameters["targets"] == ["s1"]
    assert reboot.parameters["drain_confirmed_by"] == "oncall"
    assert verify.parameters["targets"] == ["s1"]
    assert verify.parameters["require_mitigation"] is False
    assert plan.policy["continue_on_error"] is False and plan.policy["max_retries"] == 0
    assert "内核安装" in result["reply_template"] and "主机重启" in result["reply_template"]
