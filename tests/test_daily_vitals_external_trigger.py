"""外部统一任务触发 daily-vitals 综合巡检（含安全日报）的契约测试。"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


@pytest.fixture()
def vitals_db(tmp_path, monkeypatch):
    from app.db.models import Base, InspectionTierSchedule
    import app.db.base as db_base
    import app.services.inspection_tier_dispatcher as disp

    engine = create_engine(
        f"sqlite:///{tmp_path / 'daily_vitals_external.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    monkeypatch.setattr(db_base, "SessionLocal", factory)
    monkeypatch.setattr(disp, "SessionLocal", factory)
    db = factory()
    schedule = InspectionTierSchedule(
        name="daily-vitals",
        tier="DAILY",
        cron_expression="0 2 * * *",
        timezone="Asia/Shanghai",
        enabled=True,
        timeout_minutes=30,
        concurrency=5,
        categories=[{"code": "DISK", "timeout_seconds": 15}],
        thresholds={},
        include_security_daily=False,
    )
    db.add(schedule)
    db.commit()
    db.refresh(schedule)
    try:
        yield SimpleNamespace(db=db, factory=factory, schedule=schedule, engine=engine)
    finally:
        db.close()
        engine.dispose()


def _ext_job(job_id: str):
    from app.db.models import OperationJob
    from app.services.inspection_tier_dispatcher import _utcnow

    now = _utcnow()
    return OperationJob(
        id=job_id,
        job_type="mcp_tool",
        source="tool",
        source_tool="ops.inspection.run_daily_vitals",
        title="外部应用统一触发每日综合巡检",
        status="running",
        progress=35,
        risk_level="medium",
        operator="openclaw",
        target="daily-vitals",
        request_json={"arguments": {"report_date": "2026-12-18"}},
        result_json={},
        created_at=now,
        started_at=now,
        updated_at=now,
    )


def _security_result():
    summary = {
        "server_count": 1,
        "ok_count": 1,
        "failed_count": 0,
        "high_count": 0,
        "medium_count": 0,
        "login_failures_total": 2,
        "banned_ips_total": 0,
    }
    return {
        "summary": summary,
        "archive": {"md": "# daily report", "html": "<h1>daily report</h1>"},
    }


def test_run_daily_vitals_tool_registered_and_internal_dispatcher_defaults_off(monkeypatch):
    import app.services.inspection_tier_dispatcher as disp
    from app.services.mcp_capability_service import MCP_TOOL_DESCRIPTION_OVERRIDES
    from app.services.tool_registry import DAILY_OPS_TOOL_NAMES, register_builtin_tools, registry

    register_builtin_tools()
    tool = registry.get("ops.inspection.run_daily_vitals")
    assert tool is not None
    assert tool.category == "inspection_execute"
    assert tool.risk == "medium"
    assert tool.write is True
    assert tool.force_taskize is True
    assert tool.requires_confirmation is True
    assert tool.ai_callable is True
    assert tool.ai_auto_callable is False
    assert set(tool.scopes) == {"ops:read", "ops:write"}
    assert set(tool.input_schema.get("properties", {})) == {"report_date", "confirm_text"}
    assert tool.input_schema.get("additionalProperties") is False
    assert "ops.inspection.run_daily_vitals" in DAILY_OPS_TOOL_NAMES
    assert "ops.inspection.run_daily_vitals" in MCP_TOOL_DESCRIPTION_OVERRIDES

    main_source = Path("main.py").read_text(encoding="utf-8")
    assert "from app.services.inspection_tier_dispatcher import internal_dispatcher_enabled" in main_source
    assert "if not internal_dispatcher_enabled():" in main_source

    monkeypatch.delenv("OPS_TIER_DISPATCHER", raising=False)
    assert disp.internal_dispatcher_enabled() is False
    for value in ("0", "false", "off", ""):
        monkeypatch.setenv("OPS_TIER_DISPATCHER", value)
        assert disp.internal_dispatcher_enabled() is False
    for value in ("1", "true", " YES ", "on"):
        monkeypatch.setenv("OPS_TIER_DISPATCHER", value)
        assert disp.internal_dispatcher_enabled() is True


def test_execute_tier_external_reuses_unified_job_and_forces_merge(vitals_db, monkeypatch):
    import app.services.inspection_center as ic
    import app.services.inspection_tier_dispatcher as disp
    from app.db.models import OperationJob

    db = vitals_db.db
    db.add(_ext_job("ext-job-1"))
    db.commit()
    captured = {}
    sec = _security_result()

    monkeypatch.setattr(disp, "resolve_target_servers_all", lambda: [SimpleNamespace(id="srv-1")])

    def _fake_batch(db_arg, **kwargs):
        captured.update(kwargs)
        db_arg.close()
        return {"runs": [{"id": "run-1"}], "score": 97, "security_daily": sec}

    monkeypatch.setattr(ic, "run_servers_batch_inspection", _fake_batch)
    result = disp.execute_tier(
        vitals_db.schedule,
        job_id="ext-job-1",
        created_by="tool:openclaw",
        include_security_daily=True,
        report_date="2026-12-18",
    )
    assert captured["job_id"] == "ext-job-1"
    assert captured["created_by"] == "tool:openclaw"
    assert captured["server_ids"] == ["srv-1"]
    assert captured["include_security_daily"] is True
    assert captured["security_report_date"] == "2026-12-18"
    assert captured["trigger_type"] == "DAILY"
    assert result["status"] == "success"
    assert result["run_id"] == "run-1"
    assert result["security_daily"] == sec
    assert result["security_report_date"] == "2026-12-18"
    assert db.query(OperationJob).count() == 1
    db.expire_all()
    row = db.query(OperationJob).filter(OperationJob.id == "ext-job-1").first()
    assert row.status == "running"
    assert row.result_json == {}


def test_execute_tier_external_failure_propagates_without_touching_job(vitals_db, monkeypatch):
    import app.services.inspection_center as ic
    import app.services.inspection_tier_dispatcher as disp
    from app.db.models import OperationJob

    db = vitals_db.db
    db.add(_ext_job("ext-job-fail"))
    db.commit()
    monkeypatch.setattr(disp, "resolve_target_servers_all", lambda: [SimpleNamespace(id="srv-1")])

    def _boom(db_arg, **kwargs):
        db_arg.close()
        raise RuntimeError("batch transport exploded")

    monkeypatch.setattr(ic, "run_servers_batch_inspection", _boom)
    with pytest.raises(RuntimeError, match="batch transport exploded"):
        disp.execute_tier(
            vitals_db.schedule,
            job_id="ext-job-fail",
            created_by="tool:openclaw",
            include_security_daily=True,
            report_date="2026-12-18",
        )
    assert db.query(OperationJob).count() == 1
    db.expire_all()
    row = db.query(OperationJob).filter(OperationJob.id == "ext-job-fail").first()
    assert row.status == "running"
    assert row.result_json == {}
    assert row.error_message is None


def test_run_daily_vitals_handler_updates_schedule_and_formats_result(vitals_db, monkeypatch):
    import app.services.inspection_tier_dispatcher as disp
    from app.services.tool_adapters.inspection_tools import run_daily_vitals

    db = vitals_db.db
    sec = _security_result()
    captured = {}

    def _fake_execute_tier(schedule, **kwargs):
        captured["schedule_name"] = schedule.name
        captured.update(kwargs)
        return {
            "status": "success",
            "tier": "DAILY",
            "score": 96,
            "severity": "LOW",
            "reasons": ["all checks passed"],
            "server_count": 1,
            "category_count": 5,
            "issue_count": 0,
            "run_id": "run-last",
            "run_ids": ["run-1", "run-last"],
            "started_at": "2026-12-18T02:00:00",
            "finished_at": "2026-12-18T02:03:00",
            "security_daily": sec,
            "security_report_date": "2026-12-18",
        }

    monkeypatch.setattr(disp, "execute_tier", _fake_execute_tier)
    ctx = SimpleNamespace(username="openclaw", job_id="mcp-job-1", token_owner="openclaw")
    out = run_daily_vitals({"report_date": "2026-12-18"}, ctx, db)
    assert captured["schedule_name"] == "daily-vitals"
    assert captured["job_id"] == "mcp-job-1"
    assert captured["created_by"] == "tool:openclaw"
    assert captured["include_security_daily"] is True
    assert captured["report_date"] == "2026-12-18"
    assert out["ok"] is True
    assert out["status"] == "success"
    assert out["schedule_name"] == "daily-vitals"
    assert out["report_date"] == "2026-12-18"
    assert out["score"] == 96
    assert out["run_id"] == "run-last"
    assert out["run_ids"] == ["run-1", "run-last"]
    assert out["ok_count"] == 1
    assert out["failed_count"] == 0
    assert out["summary"] == sec["summary"]
    assert out["security_daily"] == sec
    assert out["archive"] == sec["archive"]
    assert "security_daily" not in out["inspection"]
    assert out["next_actions"][0]["tool"] == "ops.security_report.get_daily_report"
    assert out["next_actions"][0]["arguments"] == {"report_date": "2026-12-18"}
    assert out["next_actions"][1]["tool"] == "ops.inspection.get_run_raw_output"
    db.expire_all()
    schedule = db.query(type(vitals_db.schedule)).filter_by(name="daily-vitals").first()
    assert schedule.last_status == "success"
    assert schedule.last_error is None
    assert schedule.last_run_id == "run-last"
    assert schedule.last_run_at is not None
    assert schedule.next_run_at is not None


def test_run_daily_vitals_handler_validates_date_job_and_schedule(vitals_db):
    from app.db.models import InspectionTierSchedule
    from app.services.tool_adapters.inspection_tools import run_daily_vitals

    db = vitals_db.db
    ctx = SimpleNamespace(username="openclaw", job_id="mcp-job-1")
    with pytest.raises(HTTPException) as bad_date:
        run_daily_vitals({"report_date": "2026/12/18"}, ctx, db)
    assert bad_date.value.status_code == 400

    ctx.job_id = ""
    with pytest.raises(HTTPException) as no_job:
        run_daily_vitals({"report_date": "2026-12-18"}, ctx, db)
    assert no_job.value.status_code == 500

    db.delete(db.query(InspectionTierSchedule).filter_by(name="daily-vitals").first())
    db.commit()
    ctx.job_id = "mcp-job-1"
    with pytest.raises(HTTPException) as no_schedule:
        run_daily_vitals({"report_date": "2026-12-18"}, ctx, db)
    assert no_schedule.value.status_code == 404


def test_registry_call_requires_confirmation_and_runs_unified_job(vitals_db, monkeypatch):
    import app.services.inspection_center as ic
    import app.services.inspection_tier_dispatcher as disp
    import app.services.job_service as js
    from app.db.models import OperationJob
    from app.services.tool_context import ToolContext
    from app.services.tool_registry import register_builtin_tools, registry

    db = vitals_db.db
    factory = vitals_db.factory
    captured = {}
    sec = _security_result()
    monkeypatch.setattr(js, "SessionLocal", factory)
    monkeypatch.setattr(disp, "SessionLocal", factory)
    monkeypatch.setattr(disp, "resolve_target_servers_all", lambda: [SimpleNamespace(id="srv-1")])

    def _fake_batch(db_arg, **kwargs):
        captured.update(kwargs)
        # 模拟同一外部 job 的进度回写，验证 handler/job_service 复用该任务。
        row = db_arg.query(OperationJob).filter(OperationJob.id == kwargs["job_id"]).first()
        if row is not None:
            row.progress = 70
            row.result_json = {"progress": {"total_servers": 1, "completed_servers": 1}}
            db_arg.commit()
        return {"runs": [{"id": "run-1"}], "score": 99, "security_daily": sec}

    monkeypatch.setattr(ic, "run_servers_batch_inspection", _fake_batch)
    register_builtin_tools()
    ctx = ToolContext(
        username="openclaw",
        auth_type="tool_token",
        token_owner="openclaw",
        is_admin=False,
        scopes=["ops:read", "ops:write"],
        allow_write=True,
    )
    with pytest.raises(HTTPException) as rejected:
        registry.call(db, "ops.inspection.run_daily_vitals", {"report_date": "2026-12-18"}, ctx)
    assert rejected.value.status_code == 428
    assert rejected.value.detail["expected_confirm_text"] == "CONFIRM ops.inspection.run_daily_vitals"
    assert db.query(OperationJob).count() == 0

    accepted = registry.call(
        db,
        "ops.inspection.run_daily_vitals",
        {"confirm_text": "CONFIRM ops.inspection.run_daily_vitals", "report_date": "2026-12-18"},
        ctx,
    )
    assert accepted.get("ok") is True
    job_id = accepted.get("job_id")
    assert job_id

    row = None
    status = ""
    for _ in range(200):
        db.expire_all()
        row = db.query(OperationJob).filter(OperationJob.id == job_id).first()
        status = row.status if row else ""
        if status in ("success", "failed"):
            break
        time.sleep(0.05)
    assert status == "success", row.error_message if row else "job row missing"
    assert captured["job_id"] == job_id
    assert captured["created_by"] == "tool:openclaw"
    assert captured["include_security_daily"] is True
    assert captured["security_report_date"] == "2026-12-18"
    assert db.query(OperationJob).filter(OperationJob.job_type == "inspection_tier").count() == 0
    assert db.query(OperationJob).count() == 1
    job_result = (row.result_json or {}).get("result") or {}
    assert job_result["ok"] is True
    assert job_result["status"] == "success"
    assert job_result["archive"] == sec["archive"]
    assert job_result["security_daily"] == sec
    assert job_result["report_date"] == "2026-12-18"
    assert job_result["run_id"] == "run-1"
    db.expire_all()
    schedule = db.query(type(vitals_db.schedule)).filter_by(name="daily-vitals").first()
    assert schedule.last_status == "success"
    assert schedule.last_run_id == "run-1"
