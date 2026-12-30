"""资源监控平台只读接入：归一化、阈值评估、显式映射与 API 测试。"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.base import Base, get_db
from app.db.models import InspectionItemConfig, Server
from app.services import monitoring_platform as svc


def _sqlite_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    return engine, Session()


def _raw_server(alias="web01", **over):
    base = {
        "alias": alias,
        "type": "kvm",
        "location": "cn",
        "online4": True,
        "online6": False,
        "uptime": "10 天",
        "cpu": 12.5,
        "load_1": 0.5,
        "load_5": 0.3,
        "load_15": 0.2,
        "memory_total": 4000000,
        "memory_used": 1000000,
        "swap_total": 1000000,
        "swap_used": 100000,
        "hdd_total": 100000,
        "hdd_used": 50000,
        "network_rx": 1000,
        "network_tx": 2000,
        "network_in": 100000,
        "network_out": 200000,
        "latest_ts": 1797486342,
    }
    base.update(over)
    return base


def _snapshot(raw_servers):
    servers = [svc.normalize_server(s) for s in raw_servers]
    return {
        "updated": 1797486343,
        "servers": servers,
        "by_alias": {s["alias"]: s for s in servers},
    }


def test_normalize_units_and_percentages():
    s = svc.normalize_server(_raw_server())
    assert s["memory_used_mib"] == 1000000
    assert s["memory_pct"] == 25.0
    assert s["swap_pct"] == 10.0
    assert s["disk_pct"] == 50.0
    assert s["cpu_pct"] == 12.5
    assert s["online"] is True and s["online6"] is False


def test_normalize_zero_total_does_not_divide():
    s = svc.normalize_server(_raw_server(swap_total=0, swap_used=0, memory_total=0))
    assert s["swap_pct"] is None and s["memory_pct"] is None


def test_evaluate_levels_follow_ops_thresholds():
    thresholds = svc.thresholds_for(db=None)
    # 默认 OPS 阈值：内存 high 95 / medium 85
    low = svc.evaluate_server(svc.normalize_server(_raw_server(memory_used=1000000, memory_total=4000000)), thresholds)
    assert low["level"] == "ok"
    med = svc.evaluate_server(svc.normalize_server(_raw_server(memory_used=3600000, memory_total=4000000)), thresholds)
    assert med["level"] == "medium"
    high = svc.evaluate_server(svc.normalize_server(_raw_server(memory_used=3900000, memory_total=4000000)), thresholds)
    assert high["level"] == "high"
    disk_high = svc.evaluate_server(svc.normalize_server(_raw_server(hdd_used=95000, hdd_total=100000)), thresholds)
    assert disk_high["level"] == "high"


def test_evaluate_custom_thresholds_from_inspection_config():
    engine, db = _sqlite_session()
    try:
        db.add(InspectionItemConfig(
            item_code="monitor-test-memory", item_name="mem", category="MEMORY",
            scope_type="SERVER", enabled=True,
            config_json={"thresholds": {"mem_high_pct": 50, "mem_medium_pct": 30}},
        ))
        db.commit()
        t = svc.thresholds_for(db)
        assert t["MEMORY"]["mem_high_pct"] == 50.0
        assert t["MEMORY"]["mem_medium_pct"] == 30.0
        # 40% 在自定义阈值下应判 medium（30 <= 40 < 50）；80% 判 high
        ev = svc.evaluate_server(svc.normalize_server(_raw_server(memory_used=1600000, memory_total=4000000)), t)
        assert ev["level"] == "medium"
        ev2 = svc.evaluate_server(svc.normalize_server(_raw_server(memory_used=3200000, memory_total=4000000)), t)
        assert ev2["level"] == "high"
    finally:
        db.close()


def test_evaluate_offline():
    thresholds = svc.thresholds_for(db=None)
    ev = svc.evaluate_server(svc.normalize_server(_raw_server(online4=False, online6=False)), thresholds)
    assert ev["level"] == "offline"


def test_set_mapping_requires_existing_alias_and_is_unique(monkeypatch):
    engine, db = _sqlite_session()
    try:
        db.add_all([
            Server(name="ops-a", host="1.1.1.1", status="online"),
            Server(name="ops-b", host="2.2.2.2", status="online"),
        ])
        db.commit()
        snap = _snapshot([_raw_server("alias-a"), _raw_server("alias-b")])
        monkeypatch.setattr(svc, "fetch_snapshot", lambda cfg=None: snap)

        res = svc.set_server_mapping(db, "ops-a", "alias-a", username="admin")
        assert res["monitor_alias"] == "alias-a"
        assert db.query(Server).filter(Server.name == "ops-a").first().metadata_json["monitor_alias"] == "alias-a"

        with pytest.raises(svc.MonitoringAliasConflict):
            svc.set_server_mapping(db, "ops-b", "alias-a", username="admin")
        with pytest.raises(svc.MonitoringAliasNotFound):
            svc.set_server_mapping(db, "ops-b", "no-such", username="admin")
        with pytest.raises(svc.MonitoringServerNotFound):
            svc.set_server_mapping(db, "ghost", "alias-b", username="admin")

        cleared = svc.set_server_mapping(db, "ops-a", None, username="admin")
        assert cleared["monitor_alias"] is None
        assert "monitor_alias" not in (db.query(Server).filter(Server.name == "ops-a").first().metadata_json or {})
        # 清除后 alias 可以被另一台服务器使用
        ok = svc.set_server_mapping(db, "ops-b", "alias-a", username="admin")
        assert ok["monitor_alias"] == "alias-a"
    finally:
        db.close()


def test_mapping_preserves_other_metadata_keys(monkeypatch):
    engine, db = _sqlite_session()
    try:
        db.add(Server(name="ops-a", host="1.1.1.1", status="online", metadata_json={"group": "g1", "tags": ["t"]}))
        db.commit()
        snap = _snapshot([_raw_server("alias-a")])
        monkeypatch.setattr(svc, "fetch_snapshot", lambda cfg=None: snap)
        svc.set_server_mapping(db, "ops-a", "alias-a", username="admin")
        row = db.query(Server).filter(Server.name == "ops-a").first()
        assert row.metadata_json["group"] == "g1"
        assert row.metadata_json["tags"] == ["t"]
        assert row.metadata_json["monitor_alias"] == "alias-a"
    finally:
        db.close()


def test_overview_unconfigured_does_not_call_platform(monkeypatch):
    engine, db = _sqlite_session()
    try:
        db.add(Server(name="ops-a", host="1.1.1.1", status="online"))
        db.commit()
        monkeypatch.delenv("MONITORING_PLATFORM_URL", raising=False)
        monkeypatch.delenv("MONITORING_PLATFORM_USERNAME", raising=False)
        monkeypatch.delenv("MONITORING_PLATFORM_PASSWORD", raising=False)
        # 如果未配置仍去拉取，就会报错
        monkeypatch.setattr(svc, "fetch_snapshot", lambda cfg=None: (_ for _ in ()).throw(AssertionError("should not fetch")))
        data = svc.overview(db)
        assert data["configured"] is False
        assert data["ops"]["server_count"] == 1
        assert data["ops"]["mapped_count"] == 0
        assert data["writes_inspection_issues"] is False if "writes_inspection_issues" in data else True
        assert data["coverage"]["writes_inspection_issues"] is False
    finally:
        db.close()


def test_overview_and_servers_with_snapshot(monkeypatch):
    engine, db = _sqlite_session()
    try:
        db.add_all([
            Server(name="ops-a", host="1.1.1.1", status="online", metadata_json={"monitor_alias": "alias-a"}),
            Server(name="ops-b", host="2.2.2.2", status="online", metadata_json={"monitor_alias": "missing-alias"}),
            Server(name="ops-c", host="3.3.3.3", status="online"),
        ])
        db.commit()
        snap = _snapshot([_raw_server("alias-a", memory_used=3900000, memory_total=4000000), _raw_server("unused")])
        monkeypatch.setattr(svc, "fetch_snapshot", lambda cfg=None: snap)
        monkeypatch.setenv("MONITORING_PLATFORM_URL", "https://ssr.example.com")
        monkeypatch.setenv("MONITORING_PLATFORM_USERNAME", "u")
        monkeypatch.setenv("MONITORING_PLATFORM_PASSWORD", "p")
        data = svc.overview(db)
        assert data["configured"] is True
        assert data["platform"]["server_count"] == 2
        assert data["ops"]["mapped_count"] == 2
        assert data["ops"]["resolved_count"] == 1
        assert data["ops"]["missing_alias_count"] == 1
        assert data["evaluation_summary"]["high"] == 1

        rep = svc.servers_report(db)
        by_name = {s["name"]: s for s in rep["servers"]}
        assert by_name["ops-a"]["evaluation"]["level"] == "high"
        assert by_name["ops-b"]["platform"] is None
        assert "missing-alias" in by_name["ops-b"]["warning"]
        assert by_name["ops-c"]["mapped"] is False
        # 未映射的服务器绝不被启发式匹配到 unused
        assert by_name["ops-c"]["platform"] is None
    finally:
        db.close()


def test_api_endpoints(monkeypatch):
    from app.api import monitoring_platform as api

    engine, db = _sqlite_session()
    try:
        db.add(Server(name="ops-a", host="1.1.1.1", status="online"))
        db.commit()
        snap = _snapshot([_raw_server("alias-a")])
        monkeypatch.setattr(svc, "fetch_snapshot", lambda cfg=None: snap)
        monkeypatch.setenv("MONITORING_PLATFORM_URL", "https://ssr.example.com")
        monkeypatch.setenv("MONITORING_PLATFORM_USERNAME", "u")
        monkeypatch.setenv("MONITORING_PLATFORM_PASSWORD", "p")

        app = FastAPI()
        app.include_router(api.router)

        def _get_db():
            yield db

        app.dependency_overrides[get_db] = _get_db
        admin = {"id": 1, "username": "admin-user", "role": "admin", "is_admin": True}
        monkeypatch.setattr(api, "require_auth", lambda request, db: admin)
        monkeypatch.setattr(api, "require_admin", lambda request, db: admin)
        audits = []
        monkeypatch.setattr(api, "audit", lambda *a, **k: audits.append((a, k)))
        client = TestClient(app)

        r = client.get("/api/v2/monitoring/overview")
        assert r.status_code == 200 and r.json()["data"]["configured"] is True

        r = client.put("/api/v2/monitoring/servers/ops-a/mapping", json={"alias": "alias-a"})
        assert r.status_code == 200
        assert r.json()["data"]["monitor_alias"] == "alias-a"
        assert audits and audits[-1][0][0] == "monitoring.mapping.update"

        r = client.put("/api/v2/monitoring/servers/ops-a/mapping", json={"alias": "nope"})
        assert r.status_code == 400
        r = client.put("/api/v2/monitoring/servers/ghost/mapping", json={"alias": "alias-a"})
        assert r.status_code == 404

        r = client.get("/api/v2/monitoring/servers")
        assert r.status_code == 200
        assert r.json()["data"]["servers"][0]["monitor_alias"] == "alias-a"

        # 非管理员不能改映射
        def _forbid(request, db):
            from fastapi import HTTPException
            raise HTTPException(status_code=403, detail="Admin permission required")
        monkeypatch.setattr(api, "require_admin", _forbid)
        r = client.put("/api/v2/monitoring/servers/ops-a/mapping", json={"alias": None})
        assert r.status_code == 403
    finally:
        db.close()


def test_api_servers_unreachable_returns_503(monkeypatch):
    from app.api import monitoring_platform as api

    engine, db = _sqlite_session()
    try:
        app = FastAPI()
        app.include_router(api.router)

        def _get_db():
            yield db

        app.dependency_overrides[get_db] = _get_db
        admin = {"id": 1, "username": "admin-user", "role": "admin", "is_admin": True}
        monkeypatch.setattr(api, "require_auth", lambda request, db: admin)
        monkeypatch.setattr(api, "require_admin", lambda request, db: admin)
        monkeypatch.setattr(svc, "fetch_snapshot", lambda cfg=None: (_ for _ in ()).throw(svc.MonitoringPlatformError("down")))
        client = TestClient(app)
        r = client.get("/api/v2/monitoring/servers")
        assert r.status_code == 503
        # overview 不 503，而是把错误放进 data.error
        r2 = client.get("/api/v2/monitoring/overview")
        assert r2.status_code == 200
    finally:
        db.close()


def test_coverage_declares_no_auto_replacement():
    cov = svc.COVERAGE
    assert cov["equivalent_replacements"] == []
    assert cov["writes_inspection_issues"] is False
    assert cov["changes_inspection_schedules"] is False
