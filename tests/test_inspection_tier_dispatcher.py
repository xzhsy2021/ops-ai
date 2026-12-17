"""巡检分层调度（inspection_tier_dispatcher）回归测试。

2026-12-17 事故：
- requirements.txt 未声明 croniter → `from croniter import croniter` 失败 → dispatcher
  `compute_next_run_at` 静默降级为“下一个整点”，daily-vitals（0 2 * * *）被放大成
  每小时一次全量 SSH 巡检（约 1900 次/天 vs 预期每天 1 次）。
- schedule.timezone 从未被使用，cron 直接按 naive UTC 解释，02:00 会跑到 10:00 CST。
- 僵尸 RUNNING 只在概览页顺带回收，后台定时器从未调用 reaper。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


@pytest.fixture()
def tier_env(tmp_path, monkeypatch):
    from app.db.base import Base
    from app.services import inspection_tier_dispatcher as disp

    engine = create_engine(f"sqlite:///{tmp_path / 'tier.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    monkeypatch.setattr(disp, "SessionLocal", factory)
    session = factory()
    try:
        yield SimpleNamespace(db=session, factory=factory, engine=engine, disp=disp)
    finally:
        session.close()
        engine.dispose()


def _new_schedule(db, **overrides):
    from app.db.models import InspectionTierSchedule

    defaults = dict(
        name="daily-vitals",
        tier="DAILY",
        cron_expression="0 2 * * *",
        timezone="Asia/Shanghai",
        enabled=True,
        timeout_minutes=60,
        concurrency=5,
        categories=[{"code": "DISK"}],
        thresholds={},
        require_approval=False,
    )
    defaults.update(overrides)
    sch = InspectionTierSchedule(**defaults)
    db.add(sch)
    db.commit()
    db.refresh(sch)
    return sch


def _stale_run(db, *, updated_ago_seconds=10800):
    from app.db.models import InspectionRun
    from app.services import inspection_center as ic
    from uuid import uuid4

    now = ic._now()
    run = InspectionRun(
        id=uuid4().hex,
        scope_type="SERVER",
        scope_kind="SERVER",
        server_id="srv-1",
        trigger_type="DAILY",
        status="RUNNING",
        score=100,
        categories=["DISK"],
        summary="巡检执行中：正在执行 磁盘空间。",
        created_by="tier:DAILY",
        started_at=now - timedelta(seconds=updated_ago_seconds),
        created_at=now - timedelta(seconds=updated_ago_seconds),
        updated_at=now - timedelta(seconds=updated_ago_seconds),
    )
    db.add(run)
    db.commit()
    db.refresh(run)
    return run


def test_compute_next_run_at_interprets_cron_in_schedule_timezone():
    from app.services.inspection_tier_dispatcher import compute_next_run_at

    # 2026-12-17 02:04:55 UTC = 10:04:55 CST → 下一次本地 02:00 是 12-18 02:00 CST = 12-17 18:00 UTC
    assert compute_next_run_at("0 2 * * *", datetime(2026, 12, 17, 2, 4, 55), "Asia/Shanghai") == datetime(2026, 12, 17, 18, 0, 0)
    # 正好 18:00 UTC 已经算过，get_next 必须是严格之后
    assert compute_next_run_at("0 2 * * *", datetime(2026, 12, 17, 18, 0, 0), "Asia/Shanghai") == datetime(2026, 12, 18, 18, 0, 0)
    # 周一 03:00 Asia/Shanghai 的周刊 (0 3 * * 0)：2026-12-20 03:00 CST = 2026-12-19 19:00 UTC
    assert compute_next_run_at("0 3 * * 0", datetime(2026, 12, 17, 2, 0, 0), "Asia/Shanghai") == datetime(2026, 12, 19, 19, 0, 0)


def test_compute_next_run_at_never_falls_back_to_hourly_without_croniter(monkeypatch):
    from app.services import inspection_tier_dispatcher as disp

    monkeypatch.setattr(disp, "croniter", None)
    assert disp.compute_next_run_at("0 2 * * *", datetime(2026, 12, 17, 2, 4, 55), "Asia/Shanghai") is None


def test_compute_next_run_at_returns_none_for_invalid_cron_or_timezone():
    from app.services.inspection_tier_dispatcher import compute_next_run_at

    assert compute_next_run_at("not a cron", datetime(2026, 12, 17, 2, 4, 55), "Asia/Shanghai") is None
    assert compute_next_run_at("0 2 * * *", datetime(2026, 12, 17, 2, 4, 55), "Mars/Olympus") is None


def test_tick_once_executes_due_schedule_once_and_reschedules_in_timezone(tier_env, monkeypatch):
    disp = tier_env.disp
    db = tier_env.db
    sch = _new_schedule(db, next_run_at=datetime(2026, 12, 17, 18, 0, 0))
    calls = []
    monkeypatch.setattr(disp, "execute_tier", lambda s: calls.append(s.name) or {"status": "success", "run_id": "r-1"})
    monkeypatch.setattr(disp, "_utcnow", lambda: datetime(2026, 12, 17, 17, 59, 59))
    db.close()

    assert disp.tick_once() == []
    assert calls == []

    monkeypatch.setattr(disp, "_utcnow", lambda: datetime(2026, 12, 17, 18, 0, 1))
    results = disp.tick_once()
    assert calls == ["daily-vitals"]
    assert results and results[0]["status"] == "success"

    check = tier_env.factory()
    try:
        refreshed = check.query(type(sch)).filter_by(id=sch.id).one()
        assert refreshed.last_status == "success"
        assert refreshed.last_run_id == "r-1"
        # last_run_at=18:00:01 UTC → 下一次仍是次日 02:00 CST = 12-18 18:00 UTC
        assert refreshed.next_run_at == datetime(2026, 12, 18, 18, 0, 0)
    finally:
        check.close()


def test_tick_once_skips_all_tier_execution_when_croniter_missing(tier_env, monkeypatch):
    disp = tier_env.disp
    db = tier_env.db
    # 即使 next_run_at 已过期，缺 croniter 也不能退化为“整点就执行”
    _new_schedule(db, next_run_at=datetime(2026, 12, 17, 3, 0, 0))
    calls = []
    monkeypatch.setattr(disp, "execute_tier", lambda s: calls.append(s.name) or {"status": "success"})
    monkeypatch.setattr(disp, "croniter", None)
    monkeypatch.setattr(disp, "_utcnow", lambda: datetime(2026, 12, 17, 10, 0, 0))
    db.close()

    assert disp.tick_once() == []
    assert calls == []


def test_tick_once_skips_schedule_whose_next_run_at_cannot_be_computed(tier_env, monkeypatch):
    disp = tier_env.disp
    db = tier_env.db
    _new_schedule(db, next_run_at=None, cron_expression="not a cron")
    calls = []
    monkeypatch.setattr(disp, "execute_tier", lambda s: calls.append(s.name) or {"status": "success"})
    monkeypatch.setattr(disp, "_utcnow", lambda: datetime(2026, 12, 17, 10, 0, 0))
    db.close()

    assert disp.tick_once() == []
    assert calls == []


def test_tick_once_reaps_stale_running_inspection_runs(tier_env, monkeypatch):
    disp = tier_env.disp
    db = tier_env.db
    run = _stale_run(db)
    # 没有 enabled schedule 也会先回收僵尸
    monkeypatch.setattr(disp, "_utcnow", lambda: datetime(2026, 12, 17, 10, 0, 0))
    db.close()

    assert disp.tick_once() == []

    check = tier_env.factory()
    try:
        refreshed = check.query(type(run)).filter_by(id=run.id).one()
        assert refreshed.status == "FAILED"
        assert refreshed.finished_at is not None
        assert "自动标记为失败" in (refreshed.summary or "")
    finally:
        check.close()


def test_tick_once_keeps_fresh_running_run_untouched(tier_env, monkeypatch):
    disp = tier_env.disp
    db = tier_env.db
    run = _stale_run(db, updated_ago_seconds=10)
    monkeypatch.setattr(disp, "_utcnow", lambda: datetime(2026, 12, 17, 10, 0, 0))
    db.close()

    disp.tick_once()

    check = tier_env.factory()
    try:
        refreshed = check.query(type(run)).filter_by(id=run.id).one()
        assert refreshed.status == "RUNNING"
    finally:
        check.close()
