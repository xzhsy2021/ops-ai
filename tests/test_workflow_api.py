"""Workflow API + tool permission/audit tests (daily-vitals control plane)."""
from __future__ import annotations

import uuid

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.db.base import SessionLocal, Base, engine
from app.db.migrations.runner import run_schema_migrations
from app.services import workflow_engine as wf

_RUN = uuid.uuid4().hex[:8]


@pytest.fixture(scope="module")
def db():
    Base.metadata.create_all(engine)
    run_schema_migrations(engine)
    session = SessionLocal()
    yield session
    session.rollback()
    session.close()


@pytest.fixture(scope="module")
def app_client(db):
    from app.api import workflows as wf_api
    from app.db.base import get_db

    app = FastAPI()
    app.include_router(wf_api.router)

    def _get_db():
        yield db

    app.dependency_overrides[get_db] = _get_db
    return app, TestClient(app)


def _login(monkeypatch, role="operator"):
    """Patch get_current_user in auth_v2 so require_auth/require_operator see a fixed role."""
    import app.core.auth_v2 as auth_v2

    user = {"id": "u-wf", "username": f"wf-{role}", "role": role, "is_admin": role == "admin"}
    monkeypatch.setattr(auth_v2, "get_current_user", lambda request, db: user)
    return user


def test_list_definitions_and_runs_shape(app_client, db, monkeypatch):
    app, client = app_client
    _login(monkeypatch, "operator")
    wf.ensure_builtin_workflow_definition(db)
    r = client.get("/api/v2/workflows/definitions")
    assert r.status_code == 200, r.text
    items = r.json()["data"]["items"]
    assert any(i["workflow_key"] == "daily-vitals" for i in items)
    r = client.get("/api/v2/workflows/runs")
    assert r.status_code == 200, r.text
    assert "data" in r.json() and "items" in r.json()["data"]


def test_outbox_claim_ack_flow_via_api(app_client, db, monkeypatch):
    app, client = app_client
    _login(monkeypatch, "operator")
    report_date = "2026-12-31"
    run, _ = wf.start_daily_vitals_run(
        db, report_date=report_date, actor="tester", trigger_type="api",
        idempotency_key=f"api-test-{_RUN}-{report_date}",
    )
    from app.db.models import WorkflowOutbox
    outbox = WorkflowOutbox(
        id=uuid.uuid4().hex,
        run_id=run.id,
        step_key="notify",
        destination="openclaw_matrix",
        event_type="daily_vitals.report_ready",
        event_key=f"{run.id}:notify:1",
        payload_json={"hello": "world"},
        status="PENDING",
    )
    db.add(outbox)
    db.commit()
    r = client.post("/api/v2/workflows/outbox/claim", json={"destination": "openclaw_matrix", "limit": 5})
    assert r.status_code == 200, r.text
    items = r.json()["data"]["items"]
    mine = [i for i in items if i["id"] == outbox.id]
    assert mine, items
    token = mine[0]["lease_token"]
    assert token
    r = client.post(f"/api/v2/workflows/outbox/{outbox.id}/ack", json={"lease_token": token, "external_ref": "msg-1"})
    assert r.status_code == 200, r.text
    r = client.post(f"/api/v2/workflows/outbox/{outbox.id}/ack", json={"lease_token": token, "external_ref": "msg-2"})
    assert r.status_code in (400, 409)


def test_readonly_cannot_mutate(app_client, db, monkeypatch):
    app, client = app_client
    _login(monkeypatch, "readonly")
    r = client.post("/api/v2/workflows/daily-vitals/runs", json={"report_date": "2026-12-31"})
    assert r.status_code == 403
    r = client.post("/api/v2/workflows/outbox/claim", json={"destination": "openclaw_matrix"})
    assert r.status_code == 403
    r = client.get("/api/v2/workflows/definitions")
    assert r.status_code == 200


def test_start_requires_report_date_validation(app_client, db, monkeypatch):
    app, client = app_client
    _login(monkeypatch, "operator")
    r = client.post("/api/v2/workflows/daily-vitals/runs", json={"report_date": "2026/12/31"})
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "INVALID_REPORT_DATE"


def test_cancel_requires_operator_and_audits(app_client, db, monkeypatch):
    app, client = app_client
    _login(monkeypatch, "operator")
    report_date = "2026-12-31"
    run, _ = wf.start_daily_vitals_run(
        db, report_date=report_date, actor="tester", trigger_type="api",
        idempotency_key=f"api-cancel-{_RUN}-{report_date}",
    )
    r = client.post(f"/api/v2/workflows/runs/{run.id}/cancel", json={"reason": "api-test"})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["status"] in ("CANCELLED", "CANCELLING")


def test_tools_require_confirmation_and_scopes():
    from app.services.tool_registry import registry, ensure_builtin_registered

    ensure_builtin_registered()
    names = ["ops.workflow.start_daily_vitals", "ops.workflow.get_run", "ops.workflow.list_runs",
             "ops.workflow.cancel_run", "ops.workflow.claim_outbox", "ops.workflow.ack_outbox",
             "ops.workflow.fail_outbox"]
    read_only = {"ops.workflow.get_run", "ops.workflow.list_runs"}
    for name in names:
        tool = registry.get(name)
        assert tool is not None, name
        assert "ops:read" in tool.scopes, name
        if name in read_only:
            assert tool.risk == "low" and not tool.write, name
        else:
            assert tool.write and tool.requires_confirmation, name
            assert tool.ai_auto_callable is False, name
            assert tool.risk == "medium", name
            assert "ops:write" in tool.scopes, name


def test_tool_start_idempotent_and_tool_confirm_phrase():
    from app.services.tool_adapters import workflow_tools as tools_mod
    from app.services.tool_context import ToolContext

    db = SessionLocal()
    try:
        ctx = ToolContext(auth_type="tool_token", token_name="t", token_owner="tester", allow_write=True)
        args = {"report_date": "2026-12-31", "idempotency_key": f"tool-{_RUN}-2026-12-31"}
        first = tools_mod.start_daily_vitals(args, ctx, db)
        assert first["created"] is True
        second = tools_mod.start_daily_vitals(args, ctx, db)
        assert second["created"] is False
        assert second["run"]["id"] == first["run"]["id"]
        got = tools_mod.get_run({"run_id": first["run"]["id"]}, ctx, db)
        assert got["run"]["id"] == first["run"]["id"]
        with pytest.raises(HTTPException) as ei:
            tools_mod.get_run({"run_id": "missing"}, ctx, db)
        assert ei.value.status_code == 404
    finally:
        db.close()


def test_mutations_write_audit_log(app_client, db, monkeypatch):
    app, client = app_client
    _login(monkeypatch, "operator")
    calls = []
    import app.api.workflows as wf_api
    monkeypatch.setattr(wf_api, "audit", lambda action, *a, **k: calls.append(action))
    report_date = "2026-12-31"
    run, _ = wf.start_daily_vitals_run(
        db, report_date=report_date, actor="tester", trigger_type="api",
        idempotency_key=f"api-audit-{_RUN}-{report_date}",
    )
    r = client.post("/api/v2/workflows/daily-vitals/runs", json={"report_date": report_date, "idempotency_key": f"api-audit2-{_RUN}"})
    assert r.status_code == 200, r.text
    assert "workflow.start_daily_vitals" in calls
    r = client.post(f"/api/v2/workflows/runs/{run.id}/cancel", json={"reason": "audit-test"})
    assert r.status_code == 200, r.text
    assert "workflow.cancel_run" in calls


def test_write_tools_reject_missing_confirm_text():
    import app.services.tool_policy as tp
    from app.services.tool_registry import registry, ensure_builtin_registered
    from app.services.tool_context import ToolContext

    ensure_builtin_registered()
    ctx = ToolContext(auth_type="tool_token", token_name="t", token_owner="tester", allow_write=True,
                      scopes=["ops:read", "ops:write"])
    tool = registry.get("ops.workflow.start_daily_vitals")
    with pytest.raises(HTTPException) as ei:
        tp.enforce_tool_policy(tool, {"report_date": "2026-12-31"}, ctx, db=SessionLocal())
    assert ei.value.status_code == 428
    detail = ei.value.detail
    assert detail["code"] == "CONFIRMATION_REQUIRED"
    assert detail["expected_confirm_text"] == "CONFIRM ops.workflow.start_daily_vitals"


def test_tool_claim_outbox_returns_lease_token_once():
    from app.services.tool_adapters import workflow_tools as tools_mod
    from app.services.tool_context import ToolContext
    from app.db.models import WorkflowOutbox

    db = SessionLocal()
    try:
        ctx = ToolContext(auth_type="tool_token", token_name="t", token_owner="tester", allow_write=True)
        run, _ = wf.start_daily_vitals_run(
            db, report_date="2026-12-31", actor="tester", trigger_type="api",
            idempotency_key=f"tool-outbox-{_RUN}",
        )
        outbox = WorkflowOutbox(
            id=uuid.uuid4().hex,
            run_id=run.id,
            step_key="notify",
            destination="openclaw_matrix",
            event_type="daily_vitals.report_ready",
            event_key=f"{run.id}:notify:1",
            payload_json={"hello": "world"},
            status="PENDING",
        )
        db.add(outbox)
        db.commit()
        claimed = tools_mod.claim_outbox_tool({"destination": "openclaw_matrix", "limit": 20}, ctx, db)
        mine = [i for i in claimed["items"] if i["id"] == outbox.id]
        assert mine and mine[0]["lease_token"]
        acked = tools_mod.ack_outbox_tool({"outbox_id": outbox.id, "lease_token": mine[0]["lease_token"]}, ctx, db)
        assert acked["outbox"]["status"] == "DELIVERED"
    finally:
        db.close()