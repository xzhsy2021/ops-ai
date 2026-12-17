"""巡检项连接复用回归测试。

约束：
- 同一次服务器巡检的多个巡检项复用同一条 SSH 登录连接，逐项独立 exec；
- 被拦截的规则不建连；
- 任一项命令超时/异常后断开连接，下一项自动重新建连（逐项失败隔离）；
- local 服务器走本机 subprocess，不创建 SSH 客户端。
"""
from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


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
        id=uuid4().hex,
        scope_type="SERVER",
        scope_kind="SERVER",
        server_id=server_id,
        trigger_type="MANUAL",
        status="RUNNING",
        score=100,
        categories=["DISK"],
        summary="running",
        created_by="tester",
        created_at=now,
        updated_at=now,
    )
    session.add(run)
    session.commit()
    session.refresh(run)
    return run


def _analyzer(stdout, stderr, code):
    return ("LOW", "PASS", f"ok:{stdout.strip()}", "", {"raw": stdout})


def _spec(code, command=None, blocked_reason=None):
    return {
        "category": "DISK",
        "item_code": code,
        "item_name": f"item-{code}",
        "command": command or f"printf {code}",
        "analyze": _analyzer,
        "risk_level": "LOW",
        "blocked_reason": blocked_reason,
    }


def _fake_ssh(monkeypatch):
    created = []

    class FakeSSH:
        def __init__(self):
            self.commands = []
            self.closed = False
            self.fail_on = set()
        def exec(self, command, timeout=300):
            if self.closed:
                raise RuntimeError("exec on closed ssh")
            self.commands.append(command)
            if command in self.fail_on:
                raise TimeoutError("exec timed out after 1s")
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


def _rows(session, run_id):
    from app.db.models import InspectionItemResult
    session.expire_all()
    return session.query(InspectionItemResult).filter(InspectionItemResult.run_id == run_id).order_by(InspectionItemResult.created_at).all()


def test_multiple_items_reuse_one_ssh_connection(insp_db, monkeypatch):
    from app.services import inspection_center as ic

    created = _fake_ssh(monkeypatch)
    specs = [_spec("ITEM_A", "echo A"), _spec("ITEM_B", "echo B"), _spec("ITEM_C", "echo C"), _spec("ITEM_D", "echo D")]
    monkeypatch.setattr(ic, "_rule_execution_specs", lambda *a, **k: specs)
    monkeypatch.setattr(ic, "_load_thresholds", lambda db=None: {})
    run = _new_run(insp_db.db)

    ic.execute_server_inspection_run(insp_db.db, run_id=run.id, server_id="srv-1")

    assert len(created) == 1, "4 个巡检项应复用同一条 SSH 登录连接"
    ssh = created[0]
    assert ssh.commands == ["echo A", "echo B", "echo C", "echo D"]
    assert ssh.closed is True, "巡检结束后必须关闭连接"
    rows = _rows(insp_db.db, run.id)
    assert len(rows) == 4
    assert all(r.status == "PASS" for r in rows)
    assert [r.item_code for r in rows] == ["ITEM_A", "ITEM_B", "ITEM_C", "ITEM_D"]


def test_blocked_rule_never_opens_connection(insp_db, monkeypatch):
    from app.services import inspection_center as ic

    created = _fake_ssh(monkeypatch)
    specs = [_spec("ITEM_BLOCKED", "rm -rf /data", blocked_reason="危险命令")]
    monkeypatch.setattr(ic, "_rule_execution_specs", lambda *a, **k: specs)
    monkeypatch.setattr(ic, "_load_thresholds", lambda db=None: {})
    run = _new_run(insp_db.db)

    ic.execute_server_inspection_run(insp_db.db, run_id=run.id, server_id="srv-1")

    assert created == [], "被拦截的规则不得建立 SSH 连接"
    rows = _rows(insp_db.db, run.id)
    assert len(rows) == 1 and rows[0].status == "SKIPPED"


def test_timeout_closes_connection_and_next_item_reconnects(insp_db, monkeypatch):
    from app.services import inspection_center as ic

    created = _fake_ssh(monkeypatch)
    specs = [_spec("ITEM_A", "echo A"), _spec("ITEM_B", "echo B"), _spec("ITEM_C", "echo C")]
    orig_create = None
    import ssh_client
    orig_create = ssh_client.create_ssh_client

    def fake_create(srv, **kwargs):
        ssh = orig_create(srv, **kwargs)
        ssh.fail_on = {"echo B"}
        return ssh

    monkeypatch.setattr(ssh_client, "create_ssh_client", fake_create)
    monkeypatch.setattr(ic, "_rule_execution_specs", lambda *a, **k: specs)
    monkeypatch.setattr(ic, "_load_thresholds", lambda db=None: {})
    run = _new_run(insp_db.db)

    ic.execute_server_inspection_run(insp_db.db, run_id=run.id, server_id="srv-1")

    assert len(created) == 2, "B 超时断开后，C 应重新建连"
    assert created[0].closed is True
    assert created[1].closed is True
    assert created[0].commands == ["echo A", "echo B"]
    assert created[1].commands == ["echo C"]
    rows = _rows(insp_db.db, run.id)
    by_code = {r.item_code: r for r in rows}
    assert by_code["ITEM_A"].status == "PASS"
    assert by_code["ITEM_B"].status == "ERROR"
    assert "超时" in (by_code["ITEM_B"].message or "")
    assert by_code["ITEM_C"].status == "PASS"
    assert by_code["ITEM_C"].message == "ok:out:echo C"


def test_local_server_does_not_create_ssh(insp_db, monkeypatch):
    from app.services import inspection_center as ic

    created = _fake_ssh(monkeypatch)
    specs = [_spec("ITEM_A", "echo A")]
    monkeypatch.setattr(ic, "_rule_execution_specs", lambda *a, **k: specs)
    monkeypatch.setattr(ic, "_load_thresholds", lambda db=None: {})
    run = _new_run(insp_db.db, server_id="local")

    ic.execute_server_inspection_run(insp_db.db, run_id=run.id, server_id="local")

    assert created == []
    rows = _rows(insp_db.db, run.id)
    assert len(rows) == 1 and rows[0].status == "PASS"


def test_connection_closed_when_run_times_out_early(insp_db, monkeypatch):
    from app.services import inspection_center as ic

    created = _fake_ssh(monkeypatch)
    specs = [_spec("ITEM_A", "echo A"), _spec("ITEM_B", "echo B")]
    monkeypatch.setattr(ic, "_rule_execution_specs", lambda *a, **k: specs)
    monkeypatch.setattr(ic, "_load_thresholds", lambda db=None: {})
    ticks = iter([0.0, 0.0, 100.0, 100.0])
    monkeypatch.setattr(ic.time, "monotonic", lambda: next(ticks, 100.0))
    run = _new_run(insp_db.db)

    ic.execute_server_inspection_run(insp_db.db, run_id=run.id, server_id="srv-1", run_timeout_seconds=30)

    assert len(created) == 1
    assert created[0].closed is True
    assert created[0].commands == ["echo A"]