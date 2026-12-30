"""每日巡检合并安全日报回归测试。

约束：
- include_security_daily 默认关闭：不执行安全日报脚本、不写 SecurityDailyReport；
- 开启后所有巡检项 + 安全日报都跑在同一次 SSH 登录连接上；
- 安全日报命令失败/超时只影响自身结果，不影响常规巡检项结论与 run 状态；
- dispatcher 仅在 schedule.include_security_daily 开启时透传，并带上批次日期。
"""
from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.services.security_daily import GENERATE_REPORT_CMD


_SAMPLE_MD = """### 1. 今日登录记录 (aureport, 最近25条)

Login Report
<no events of interest were found>

### 2. 今日登录失败次数: 0

### 3. 今日账户变更
无

### 4. 当前被 fail2ban 封禁的 IP
   - Banned IP list: 

### 5. 系统负载
 08:00:01 up 21 days, 17:16,  0 user,  load average: 0.23, 0.05, 0.02
"""


@pytest.fixture()
def insp_db(tmp_path, monkeypatch):
    from app.db.base import Base

    engine = create_engine(f"sqlite:///{tmp_path / 'insp.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = factory()
    import app.db.base as db_base
    monkeypatch.setattr(db_base, "SessionLocal", factory, raising=False)
    try:
        yield SimpleNamespace(db=session, factory=factory)
    finally:
        session.close()
        engine.dispose()


def _new_run(session, server_id="srv-1"):
    from app.db.models import InspectionRun
    from app.services.inspection_center import _now

    now = _now()
    run = InspectionRun(
        id=uuid4().hex, scope_type="SERVER", scope_kind="SERVER", server_id=server_id,
        trigger_type="DAILY", status="RUNNING", score=100, categories=["DISK"],
        summary="running", created_by="tester", created_at=now, updated_at=now,
    )
    session.add(run)
    session.commit()
    session.refresh(run)
    return run


def _analyzer(stdout, stderr, code):
    return ("LOW", "PASS", f"ok:{stdout.strip()}", "", {"raw": stdout})


def _spec(code, command):
    return {"category": "DISK", "item_code": code, "item_name": f"item-{code}",
            "command": command, "analyze": _analyzer, "risk_level": "LOW",
            "blocked_reason": None}


def _fake_ssh(monkeypatch, fail_on=None):
    created = []
    fail_on = set(fail_on or ())

    class FakeSSH:
        def __init__(self):
            self.commands = []
            self.closed = False

        def exec(self, command, timeout=300):
            if self.closed:
                raise RuntimeError("exec on closed ssh")
            self.commands.append(command)
            if command in fail_on:
                raise TimeoutError("exec timed out after 1s")
            if command == GENERATE_REPORT_CMD:
                return 0, _SAMPLE_MD, ""
            return 0, f"out:{command}", ""

        def close(self):
            self.closed = True

    def fake_create(srv, **kwargs):
        ssh = FakeSSH()
        created.append(ssh)
        return ssh

    from app.domain.inventory import inventory
    monkeypatch.setattr(inventory, "get_server", lambda name: {"name": name})
    import ssh_client
    monkeypatch.setattr(ssh_client, "create_ssh_client", fake_create)
    return created


def test_flag_off_does_not_run_security_daily(insp_db, monkeypatch):
    from app.services import inspection_center as ic
    from app.db.models import SecurityDailyReport

    created = _fake_ssh(monkeypatch)
    specs = [_spec("ITEM_A", "echo A"), _spec("ITEM_B", "echo B")]
    monkeypatch.setattr(ic, "_rule_execution_specs", lambda *a, **k: specs)
    monkeypatch.setattr(ic, "_load_thresholds", lambda db=None: {})
    run = _new_run(insp_db.db)

    detail = ic.execute_server_inspection_run(insp_db.db, run_id=run.id, server_id="srv-1")

    assert created[0].commands == ["echo A", "echo B"]
    assert detail["run"]["status"] == "SUCCESS"
    assert "security_daily" not in (detail["run"].get("metadata") or {})
    assert insp_db.db.query(SecurityDailyReport).count() == 0


def test_flag_on_reuses_same_ssh_session_for_security_daily(insp_db, monkeypatch):
    from app.services import inspection_center as ic
    from app.db.models import SecurityDailyReport

    created = _fake_ssh(monkeypatch)
    specs = [_spec("ITEM_A", "echo A"), _spec("ITEM_B", "echo B")]
    monkeypatch.setattr(ic, "_rule_execution_specs", lambda *a, **k: specs)
    monkeypatch.setattr(ic, "_load_thresholds", lambda db=None: {})
    run = _new_run(insp_db.db)

    detail = ic.execute_server_inspection_run(
        insp_db.db, run_id=run.id, server_id="srv-1",
        include_security_daily=True, security_report_date="2026-12-17",
    )

    assert len(created) == 1, "巡检项与安全日报必须复用同一次 SSH 登录"
    ssh = created[0]
    assert ssh.closed is True
    assert ssh.commands[:2] == ["echo A", "echo B"]
    assert ssh.commands[2] == "command -v aureport || true"
    assert ssh.commands[3] == GENERATE_REPORT_CMD
    assert detail["run"]["status"] == "SUCCESS"
    sec = detail["run"]["metadata"]["security_daily"]
    assert sec["ok"] is True and sec["server"] == "srv-1"
    assert sec["summary"]["login_failures"] == 0
    row = insp_db.db.query(SecurityDailyReport).filter_by(server_name="srv-1", report_date="2026-12-17").first()
    assert row is not None and row.status == "ok"
    assert row.report_path == "generated::2026-12-17"
    assert row.raw_md.strip() == _SAMPLE_MD.strip()


def test_security_daily_failure_does_not_break_inspection(insp_db, monkeypatch):
    from app.services import inspection_center as ic
    from app.db.models import SecurityDailyReport, InspectionItemResult

    created = _fake_ssh(monkeypatch, fail_on={GENERATE_REPORT_CMD})
    specs = [_spec("ITEM_A", "echo A"), _spec("ITEM_B", "echo B")]
    monkeypatch.setattr(ic, "_rule_execution_specs", lambda *a, **k: specs)
    monkeypatch.setattr(ic, "_load_thresholds", lambda db=None: {})
    run = _new_run(insp_db.db)

    detail = ic.execute_server_inspection_run(
        insp_db.db, run_id=run.id, server_id="srv-1",
        include_security_daily=True, security_report_date="2026-12-17",
    )

    assert detail["run"]["status"] == "SUCCESS"
    rows = insp_db.db.query(InspectionItemResult).filter_by(run_id=run.id).all()
    assert [r.status for r in rows] == ["PASS", "PASS"]
    sec = detail["run"]["metadata"]["security_daily"]
    assert sec["ok"] is False
    assert "现场生成中断" in sec["error"] or "timed out" in sec["error"]
    # 失败时至少落一条 missing 状态，方便查询当天没采到
    assert insp_db.db.query(SecurityDailyReport).filter_by(server_name="srv-1", report_date="2026-12-17").first() is not None


def test_batch_with_security_daily_aggregates_and_archives(insp_db, monkeypatch):
    from app.services import inspection_center as ic
    from app.services import security_daily as sd

    monkeypatch.setattr(ic, "resolve_servers_for_inspection",
                        lambda *a, **k: {"eligible_ids": ["srv-1"], "skipped": [], "total_requested": 1})
    calls = []

    def _fake_worker(**kwargs):
        calls.append(kwargs)
        return {"run": {"id": "run-1", "metadata": {"security_daily": {
            "server": "srv-1", "report_date": "2026-12-17", "ok": True, "status": "ok",
            "max_risk": "LOW", "summary": {"login_failures": 0, "banned_ips": 0},
        }}}}

    monkeypatch.setattr(ic, "_run_one_server_in_new_session", _fake_worker)
    captured = {}

    def _fake_aggregate(db, results, *, report_date, created_by="security_daily"):
        captured["results"] = results
        captured["report_date"] = report_date
        captured["created_by"] = created_by
        return {"summary": {"ok_count": 1}, "archive": {"md": "r1"}}

    monkeypatch.setattr(sd, "aggregate_and_archive", _fake_aggregate)

    out = ic.run_servers_batch_inspection(
        insp_db.db, server_ids=["srv-1"], categories=["DISK"], trigger_type="DAILY",
        created_by="tier:DAILY", include_security_daily=True, security_report_date="2026-12-17",
    )

    assert calls and calls[0]["include_security_daily"] is True
    assert calls[0]["security_report_date"] == "2026-12-17"
    assert captured["report_date"] == "2026-12-17"
    assert captured["results"][0]["server"] == "srv-1"
    assert out["security_daily"]["summary"]["ok_count"] == 1


def test_batch_without_security_daily_does_not_pass_new_kwargs(insp_db, monkeypatch):
    from app.services import inspection_center as ic

    monkeypatch.setattr(ic, "resolve_servers_for_inspection",
                        lambda *a, **k: {"eligible_ids": ["srv-1"], "skipped": [], "total_requested": 1})
    calls = []

    def _fake_worker(**kwargs):
        calls.append(kwargs)
        return {"run": {"id": "run-1"}}

    monkeypatch.setattr(ic, "_run_one_server_in_new_session", _fake_worker)
    out = ic.run_servers_batch_inspection(insp_db.db, server_ids=["srv-1"], categories=["DISK"])
    assert calls and "include_security_daily" not in calls[0]
    assert "security_daily" not in out

def _new_schedule(db, **overrides):
    from app.db.models import InspectionTierSchedule

    defaults = dict(
        name="daily-vitals", tier="DAILY", cron_expression="0 2 * * *",
        timezone="Asia/Shanghai", enabled=True, timeout_minutes=60, concurrency=5,
        categories=[{"code": "DISK"}], thresholds={}, require_approval=False,
    )
    defaults.update(overrides)
    sch = InspectionTierSchedule(**defaults)
    db.add(sch)
    db.commit()
    db.refresh(sch)
    return sch


def test_dispatcher_passes_flag_and_report_date_when_enabled(insp_db, monkeypatch):
    from app.services import inspection_center as ic
    from app.services import inspection_tier_dispatcher as disp
    from app.db.models import OperationJob

    monkeypatch.setattr(disp, "SessionLocal", insp_db.factory)
    monkeypatch.setattr(disp, "resolve_target_servers_all", lambda: [SimpleNamespace(id="srv-1")])
    captured = {}

    def _fake_batch(db, **kwargs):
        captured.update(kwargs)
        return {"runs": [], "security_daily": {"summary": {"report_date": kwargs["security_report_date"]}, "archive": {"md": "r1"}}}

    monkeypatch.setattr(ic, "run_servers_batch_inspection", _fake_batch)
    sch = _new_schedule(insp_db.db, include_security_daily=True)

    result = disp.execute_tier(sch)

    assert captured["include_security_daily"] is True
    assert captured["security_report_date"] and len(captured["security_report_date"]) == 10
    assert result["status"] == "success"
    assert result["security_daily"]["summary"]["report_date"] == captured["security_report_date"]
    insp_db.db.expire_all()
    job = insp_db.db.query(OperationJob).order_by(OperationJob.created_at.desc()).first()
    assert job is not None and job.result_json["security_daily"]["archive"]["md"] == "r1"


def test_dispatcher_does_not_pass_flag_when_disabled(insp_db, monkeypatch):
    from app.services import inspection_center as ic
    from app.services import inspection_tier_dispatcher as disp

    monkeypatch.setattr(disp, "SessionLocal", insp_db.factory)
    monkeypatch.setattr(disp, "resolve_target_servers_all", lambda: [SimpleNamespace(id="srv-1")])
    captured = {}

    def _fake_batch(db, **kwargs):
        captured.update(kwargs)
        return {"runs": []}

    monkeypatch.setattr(ic, "run_servers_batch_inspection", _fake_batch)
    sch = _new_schedule(insp_db.db)

    result = disp.execute_tier(sch)

    assert "include_security_daily" not in captured
    assert "security_report_date" not in captured
    assert "security_daily" not in result
