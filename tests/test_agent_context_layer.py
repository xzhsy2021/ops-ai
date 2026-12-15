"""Agent Context Layer 契约测试（Phase 1）。

覆盖 docs/agent-integration-abstraction-layer.md 第 6 章 Phase 1 项：
pack revision 稳定性、facts 与 DB 一致性、flow guide 步骤工具名存在
于 registry、缓存协议、MCP annotations 映射、教训库初版（八轮故障）。
"""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


def _sqlite_session(tmp_path):
    from app.db.models import Base

    engine = create_engine(
        f"sqlite:///{tmp_path / 'agent_context_layer.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    return engine, Session


@pytest.fixture()
def env(tmp_path):
    engine, Session = _sqlite_session(tmp_path)
    db = Session()
    try:
        from app.db.models import Service, System
        from app.services.tool_registry import register_builtin_tools

        # 种子：crypto-trader 前端发版实例（渲染测试依赖；真实生产配置同构）
        db.add(System(name="crypto-trader", display_name="量化"))
        db.flush()
        db.add(Service(
            name="crypto-trader-web",
            system_name="crypto-trader",
            display_name="前端",
            template_variables={"deploy_path": "/data/web", "update_script": "./www.sh"},
            servers=["203.0.113.10"],
        ))
        db.commit()
        register_builtin_tools()
        yield db
    finally:
        db.close()
        engine.dispose()


@pytest.fixture()
def ctx():
    from app.services.tool_context import ToolContext

    return ToolContext(
        username="tester",
        auth_type="session",
        is_admin=True,
        scopes=["ops:read", "ops:write", "*"],
        allow_write=True,
    )


def _call(db, name, args, ctx):
    from app.services.tool_registry import registry

    return registry.call(db, name, args, ctx)["result"]


# ──────────────────────────────────────────────────────────────
# pack 结构与 revision 协议
# ──────────────────────────────────────────────────────────────


def test_pack_structure_and_revision_stability(env, ctx):
    """pack 六区块齐全；同库同 agent 两次组装 revision 一致。"""
    from app.services import agent_context

    p1 = agent_context.build_context_pack(env, ctx, agent_name="zeroclaw")
    p2 = agent_context.build_context_pack(env, ctx, agent_name="zeroclaw")
    assert p1["pack_revision"] == p2["pack_revision"]
    for key in ("capabilities", "facts", "flows", "lessons", "agent_name", "channel"):
        assert key in p1, key
    # 不同 agent_name → 不同 revision（视图区分）
    p3 = agent_context.build_context_pack(env, ctx, agent_name="openclaw")
    assert p3["pack_revision"] != p1["pack_revision"]


def test_pack_cache_protocol_via_tool(env, ctx):
    """cached_revision 命中 → unchanged 轻量响应；过期 → 全量。"""
    r1 = _call(env, "ops.integration.get_context_pack", {"agent_name": "zeroclaw"}, ctx)
    r2 = _call(
        env,
        "ops.integration.get_context_pack",
        {"agent_name": "zeroclaw", "cached_revision": r1["pack_revision"]},
        ctx,
    )
    assert r2.get("unchanged") is True
    assert "capabilities" not in r2  # 轻量响应不带全量

    r3 = _call(
        env,
        "ops.integration.get_context_pack",
        {"agent_name": "zeroclaw", "cached_revision": "0" * 64},
        ctx,
    )
    assert "capabilities" in r3 and r3["pack_revision"] == r1["pack_revision"]


def test_pack_include_tools_false_trims_enumeration(env, ctx):
    """include_tools=False 省略 120+ 工具明细但保留计数。"""
    r = _call(
        env,
        "ops.integration.get_context_pack",
        {"agent_name": "t", "include_tools": False},
        ctx,
    )
    assert "tools" not in r["capabilities"]
    assert r["capabilities"]["tool_count"] >= 100
    assert r["capabilities"]["tolerances"] and r["capabilities"]["forbidden"]


# ──────────────────────────────────────────────────────────────
# facts 与 DB 一致性（C 类根因的解：拿不到不存在的服务名）
# ──────────────────────────────────────────────────────────────


def test_facts_reflect_db_systems_services_rooms(env, ctx):
    """pack facts 从 DB 实时组装：注入系统/服务/房间后立即出现在 pack。"""
    from app.db.models import Service, System

    system = System(
        name="layer-test-sys",
        display_name="分层测试",
        message_routing={"rooms": [{"conversation_id": "!layer-room:example.com"}]},
    )
    env.add(system)
    env.flush()
    env.add(Service(name="layer-test-svc", system_name="layer-test-sys", display_name="svc"))
    env.commit()

    r = _call(env, "ops.integration.get_context_pack", {"agent_name": "t"}, ctx)
    entry = [f for f in r["facts"]["systems"] if f["name"] == "layer-test-sys"]
    assert entry, "新增系统应出现在 facts"
    assert entry[0]["services"] == ["layer-test-svc"]
    assert entry[0]["rooms"] == ["!layer-room:example.com"]

    env.rollback()


# ──────────────────────────────────────────────────────────────
# flow guide：工具名存在性 + 样例正确性（B/C 类根因的解）
# ──────────────────────────────────────────────────────────────


def test_flow_guide_tools_exist_in_registry(env, ctx):
    """flow guide 引用的每个工具名必须真实注册——消灭'按记忆调用不存在工具'。"""
    from app.services.tool_registry import registry

    r = _call(env, "ops.integration.get_flow_guide", {"flow_id": "frontend-release"}, ctx)
    assert r["atomic"] is True
    for step in r["steps"]:
        tool_name = step.get("tool", "")
        if tool_name.startswith("ops."):
            assert registry.get(tool_name), f"flow 引用未注册工具: {tool_name}"
    # 票据链路三件套必须都在
    listed = registry.list_tools(env, ctx, include_disabled=False, include_schema=False, limit=2000)
    names = {t["name"] for t in listed["tools"]}
    for must in (
        "ops.routing.resolve_message_target",
        "ops.approval.prepare_plan",
        "ops.approval.execute_plan",
    ):
        assert must in names


def test_flow_guide_steps_template_carries_real_service(env, ctx):
    """steps_template 参数化（Phase 4b）：默认渲染 crypto-trader 实例
    （zeroclaw 现行调用向后兼容），SERVICE_CONTROL 带真实服务名。"""
    r = _call(env, "ops.integration.get_flow_guide", {"flow_id": "frontend-release"}, ctx)
    svc = r["steps_template"]["SERVICE_CONTROL"]["parameters"]["action_parameters"]
    assert r.get("rendered_for_system") == "crypto-trader"
    assert svc["service_name"] == "crypto-trader-web"
    assert svc["system_name"] == "crypto-trader"
    assert svc["targets"] == ["203.0.113.10"]
    upload = r["steps_template"]["FILE_UPLOAD"]["parameters"]["action_parameters"]
    assert upload["package_name"] == "crypto-trader-web.tar.gz"
    assert upload["remote_path"].startswith("/data/web/")


def test_flow_guide_render_for_other_system(env, ctx):
    """参数化实例化：给其他系统建前端服务+环境后，同一 flow 渲染出该系统
    的真实配置——换系统零代码改动。"""
    from app.db.models import Service, System, SystemEnvironment

    env.add(System(name="layer-cms", display_name="CMS"))
    env.flush()
    env.add(Service(
        name="cms-frontend",
        system_name="layer-cms",
        display_name="前端",
        template_variables={"deploy_path": "/opt/cms", "update_script": "./deploy.sh"},
    ))
    env.add(SystemEnvironment(system_name="layer-cms", name="test", servers=[{"id": "cms-srv-1"}]))
    env.commit()

    r = _call(env, "ops.integration.get_flow_guide", {"flow_id": "frontend-release", "system_name": "layer-cms"}, ctx)
    assert r["rendered_for_system"] == "layer-cms"
    svc = r["steps_template"]["SERVICE_CONTROL"]["parameters"]["action_parameters"]
    assert svc["system_name"] == "layer-cms"
    assert svc["service_name"] == "cms-frontend"
    assert svc["targets"] == ["cms-srv-1"]
    assert svc["compose_dir"] == "/opt/cms"
    upload = r["steps_template"]["FILE_UPLOAD"]["parameters"]["action_parameters"]
    assert upload["package_name"] == "cms-frontend.tar.gz"
    assert upload["remote_path"] == "/opt/cms/cms-frontend.tar.gz"
    # flow_revision 只对模板计算：同一 flow 不同系统实例 revision 相同
    default_r = _call(env, "ops.integration.get_flow_guide", {"flow_id": "frontend-release"}, ctx)
    assert r["flow_revision"] == default_r["flow_revision"]


def test_flow_guide_render_unknown_system_keeps_placeholders(env, ctx):
    """未知系统：占位符原样保留 + render_warning 提示——不臆测配置。"""
    r = _call(
        env, "ops.integration.get_flow_guide",
        {"flow_id": "frontend-release", "system_name": "no-such-system"}, ctx,
    )
    svc = r["steps_template"]["SERVICE_CONTROL"]["parameters"]["action_parameters"]
    assert "<SYSTEM>" in svc["system_name"] or svc["system_name"] == "no-such-system"
    assert svc["service_name"] == "<SERVICE>"
    assert "render_warning" in r and "no-such-system" in r["render_warning"]


def test_flow_guide_unknown_id_returns_index(env, ctx):
    r = _call(env, "ops.integration.get_flow_guide", {"flow_id": "no-such-flow"}, ctx)
    assert "error" in r and "flow_ids" in r
    listing = _call(env, "ops.integration.get_flow_guide", {"list_only": True}, ctx)
    assert set(listing["flow_ids"]) == {
        "frontend-release",
        "package-pull-release",
        "service-restart",
        "service-update",
        "dovo-bg-release",
        "dovo-frontend-release",
        "ad-hoc-exec",
    }


def test_flow_guide_listings_match_titles():
    from app.services.agent_context import FLOW_GUIDES, list_flow_ids

    assert list_flow_ids() == sorted(FLOW_GUIDES)
    for flow_id, flow in FLOW_GUIDES.items():
        assert flow["steps"] and flow["hard_rules"], flow_id
        assert flow["steps"][0]["n"] == 1  # 步骤从 1 连续编号
        for i, step in enumerate(flow["steps"], start=1):
            assert step["n"] == i, (flow_id, step["n"])


def test_frontend_release_flow_verified_end_to_end(env, ctx):
    """前端发版流程经端到端验证（2026-09-01 zeroclaw 元指令版全链路成功），
    verified 字段随 flow 进入 revision——流程定义任何变更（含验证状态）
    都会改变 flow_revision，缓存协议自动传播。"""
    r = _call(env, "ops.integration.get_flow_guide", {"flow_id": "frontend-release"}, ctx)
    assert "2026-09-01" in r.get("verified", ""), "发版流程应标注端到端验证日期"
    assert r["atomic"] is True


# ──────────────────────────────────────────────────────────────
# MCP annotations 映射（补充①）
# ──────────────────────────────────────────────────────────────


def test_pack_tools_carry_mcp_annotations(env, ctx):
    """每个工具条目带 readOnly/destructiveHint/idempotentHint 映射。"""
    r = _call(env, "ops.integration.get_context_pack", {"agent_name": "t"}, ctx)
    tools = r["capabilities"]["tools"]
    assert tools, "默认应包含工具明细"
    for tool in tools:
        ann = tool.get("mcp_annotations", {})
        assert set(ann) >= {"readOnly", "destructiveHint", "idempotentHint"}, tool["name"]
        # 写工具必非只读
        if tool.get("write"):
            assert ann["readOnly"] is False, tool["name"]
    # 审批执行工具应在列且带注解
    by_name = {t["name"]: t for t in tools}
    assert "ops.approval.execute_plan" in by_name


# ──────────────────────────────────────────────────────────────
# 教训库初版（八轮故障；superseded 条目标注失效原因）
# ──────────────────────────────────────────────────────────────


def test_lessons_initial_set_covers_eight_rounds(env, ctx):
    """8 条教训、3 条 superseded（摘要系列 L001/L002 + 参数系列 L005）、
    superseded 必带失效说明——D 类根因的解。"""
    r = _call(env, "ops.integration.get_context_pack", {"agent_name": "t"}, ctx)
    lessons = r["lessons"]
    assert len(lessons) >= 8
    superseded = [l for l in lessons if l["status"] == "superseded"]
    active = [l for l in lessons if l["status"] == "active"]
    assert len(superseded) == 3
    assert all(l.get("superseded_note") for l in superseded)
    assert active, "至少保留活跃教训"
    # 关键教训在场：execute_plan 四参数 + 服务名以 facts 为准
    patterns = " ".join(l["pattern"] + l["guidance"] for l in lessons)
    assert "execute_plan 只需 4 个参数" in patterns
    assert "crypto-trader-web" in patterns or "服务名以 pack facts" in patterns
    ids = [l["id"] for l in lessons]
    assert len(ids) == len(set(ids)), "教训 ID 必须唯一"


def test_pack_next_step_present(env, ctx):
    """pack 返回自带 next_step 引导（agent 接到 pack 后知道下一步）。"""
    r = _call(env, "ops.integration.get_context_pack", {"agent_name": "t"}, ctx)
    assert "get_flow_guide" in r["next_step"]
    g = _call(env, "ops.integration.get_flow_guide", {"flow_id": "service-restart"}, ctx)
    assert "atomic" in g["next_step"]


# ──────────────────────────────────────────────────────────────
# Phase 2：教训回写（save_lesson）
# ──────────────────────────────────────────────────────────────


def test_save_lesson_pending_idempotent_and_pack_merge(env, ctx):
    """回写默认 pending + 同 pattern 幂等更新 + 管理端确认后入 pack 正文。

    pending 不入 pack 正文（防污染）；激活后出现且 DB 记录优先于内置同 pattern。
    """
    from app.db.models import AgentLesson

    r1 = _call(
        env,
        "ops.integration.save_lesson",
        {
            "pattern": "目标服务器磁盘只读导致上传失败",
            "guidance": "先检查挂载与磁盘余量再重试上传",
            "evidence": "plan=dbg, step-1-upload FAILED",
            "severity": "warning",
            "agent_name": "zeroclaw",
        },
        ctx,
    )
    assert r1["status"] == "pending" and not r1["updated"]
    lesson_id = r1["lesson_id"]

    # 幂等：同 pattern 再回写 → 更新而非新增
    r2 = _call(
        env,
        "ops.integration.save_lesson",
        {"pattern": "目标服务器磁盘只读导致上传失败", "guidance": "先修复磁盘再重试"},
        ctx,
    )
    assert r2["updated"] is True and r2["lesson_id"] == lesson_id
    assert (
        env.query(AgentLesson)
        .filter(AgentLesson.pattern == "目标服务器磁盘只读导致上传失败", AgentLesson.status == "pending")
        .count()
        == 1
    )

    # pending 不入 pack 正文
    pack = _call(env, "ops.integration.get_context_pack", {"agent_name": "t"}, ctx)
    assert not any("磁盘只读" in l["pattern"] for l in pack["lessons"])

    # 管理端确认 → active → 入 pack 正文且 revision 变化
    row = env.get(AgentLesson, lesson_id)
    row.status = "active"
    env.commit()
    pack2 = _call(env, "ops.integration.get_context_pack", {"agent_name": "t"}, ctx)
    merged = [l for l in pack2["lessons"] if "磁盘只读" in l["pattern"]]
    assert merged and merged[0]["origin"] == "agent" and merged[0]["status"] == "active"
    assert pack2["pack_revision"] != pack["pack_revision"]


def test_save_lesson_validation_and_severity_default(env, ctx):
    """缺 pattern/guidance 业务校验拒绝；非法 severity 落回 info。"""
    from app.services import agent_context as ac

    try:
        ac.save_lesson(env, pattern="   ", guidance="x")
        raised = False
    except ValueError:
        raised = True
    assert raised

    r = _call(
        env,
        "ops.integration.save_lesson",
        {"pattern": "验证 severity 兜底", "guidance": "ok", "severity": "bogus"},
        ctx,
    )
    assert r["status"] == "pending"
    from app.db.models import AgentLesson

    row = env.get(AgentLesson, r["lesson_id"])
    assert row.severity == "info"
    assert row.origin == "agent"


def test_db_superseded_overrides_builtin_lesson(env, ctx):
    """DB 中同 pattern 的 superseded 记录优先于内置教训——管理端可把内置
    条目置失效（Phase 2 supersede 工作流的机制验证）。"""
    from datetime import datetime, timezone

    from app.db.models import AgentLesson

    builtin = next(l for l in _builtin_lessons() if l["status"] == "active")
    env.add(
        AgentLesson(
            id="Mtest01",
            pattern=builtin["pattern"],
            guidance=builtin["guidance"],
            status="superseded",
            origin="manual",
            superseded_note="测试：人工置失效",
            created_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
        )
    )
    env.commit()
    pack = _call(env, "ops.integration.get_context_pack", {"agent_name": "t"}, ctx)
    hits = [l for l in pack["lessons"] if l["pattern"] == builtin["pattern"]]
    assert len(hits) == 1, "同 pattern 不应出现内置+DB 双条"
    assert hits[0]["status"] == "superseded" and hits[0]["origin"] == "manual"


def _builtin_lessons():
    from app.services.agent_context import LESSONS

    return LESSONS


# ──────────────────────────────────────────────────────────────
# Phase 3：契约自动化（facts 全量 + args_hint/steps_template/annotations 校验）
# ──────────────────────────────────────────────────────────────


def test_facts_auto_assembly_full(env, ctx):
    """facts 全自动化：systems + approvers + environments 一次到位。"""
    from app.db.models import Service, System, SystemEnvironment

    env.add(
        System(
            name="layer-auto-sys",
            display_name="自动化",
            message_routing={
                "rooms": [{"channel": "matrix", "channel_account_id": "default", "conversation_id": "!auto:example.com"}],
                "approvers": [{"channel": "matrix", "channel_account_id": "default", "sender_id": "@auto-approver:example.com"}],
            },
        )
    )
    env.flush()
    env.add(Service(name="auto-svc", system_name="layer-auto-sys", display_name="s"))
    env.add(SystemEnvironment(system_name="layer-auto-sys", name="test"))
    env.commit()

    pack = _call(env, "ops.integration.get_context_pack", {"agent_name": "t", "include_tools": False}, ctx)
    facts = pack["facts"]
    assert set(facts) >= {"systems", "approvers", "environments"}
    entry = [f for f in facts["systems"] if f["name"] == "layer-auto-sys"][0]
    assert entry["services"] == ["auto-svc"]
    assert entry["rooms"] == ["!auto:example.com"]
    assert entry["approvers"] == ["@auto-approver:example.com"]
    assert "@auto-approver:example.com" in [a["sender_id"] for a in facts["approvers"]]
    assert "test" in facts["environments"]


def test_flow_guide_contract_no_drift(env, ctx):
    """Phase 3 核心：args_hint 键 ∈ 工具 schema、steps_template 参数键 ∈ 执行器
    读取口径——任何漂移即测试失败（消灭 C 类根因的机制化）。"""
    from app.services.agent_context import validate_flow_guide_contract

    report = validate_flow_guide_contract(env, ctx)
    assert report["ok"], f"flow guide 契约漂移: {report['violations']}"


def test_flow_guide_contract_detects_drift(env, ctx):
    """校验器本身要能抓住漂移（反向验证：注入非法键必须被逮住）。"""
    from app.services import agent_context as ac

    original = ac.FLOW_GUIDES["frontend-release"]["steps"][2]["args_hint"]
    try:
        ac.FLOW_GUIDES["frontend-release"]["steps"][2]["args_hint"] = dict(original, bogus_key="x")
        report = ac.validate_flow_guide_contract(env, ctx)
        assert not report["ok"]
        assert any("bogus_key" in v for v in report["violations"])
    finally:
        ac.FLOW_GUIDES["frontend-release"]["steps"][2]["args_hint"] = original
    # 恢复后再校验必须干净
    assert ac.validate_flow_guide_contract(env, ctx)["ok"]


def test_capability_annotations_sync(env, ctx):
    """MCP annotations 与 registry risk/write 推导关系同步校验。"""
    from app.services.agent_context import validate_capability_annotations

    report = validate_capability_annotations(env, ctx)
    assert report["ok"], f"annotations 漂移: {report['violations']}"


def test_execute_plan_next_step_guides_by_status():
    """execute_plan 结果引导按状态分派（SUCCEEDED/PARTIAL_FAILED/FAILED）。"""
    import inspect
    import sys as _sys

    code = _sys.modules["app.services.tool_adapters.approval_tools"].__dict__
    # 结果组装（含状态分派 next_step）已抽成模块级 helper，同步返回与后台 job.result 共用
    src = inspect.getsource(code["_approval_execution_result"])
    assert "PARTIAL_FAILED" in src and "save_lesson" in src
    assert "失败计划是终态" in src
    assert "不要重新执行" in src or "不能重试 execute_plan" in src
    # 范围纪律（2026-09-08）：回执不得把他人请求列为待确认项/主动请缨
    assert "范围纪律" in src, "next_step 必须包含房间待办范围纪律"
    assert "不汇总房间待办" in src or "不要汇总房间待办" in src


# ──────────────────────────────────────────────────────────────
# Phase 4：heartbeat_ops（审批催办闭环）
# ──────────────────────────────────────────────────────────────


def _mk_pending_plan(db, *, expires_in_minutes, age_minutes=0):
    from datetime import datetime, timedelta, timezone

    from app.db.models import ExecutionPlan

    now = datetime.now(timezone.utc)
    plan = ExecutionPlan(
        id=f"hb-{expires_in_minutes}-{age_minutes}",
        plan_digest=f"digest-{expires_in_minutes}-{age_minutes}",
        system_name="crypto-trader",
        service_name="crypto-trader-web",
        environment="test",
        channel="matrix",
        channel_account_id="default",
        room_id="!hb-room:example.com",
        request_event_id="$hb-evt",
        request_sender_id="@requester:example.com",
        status="PENDING_APPROVAL",
        created_at=now - timedelta(minutes=age_minutes),
        expires_at=now + timedelta(minutes=expires_in_minutes),
    )
    db.add(plan)
    db.commit()
    return plan


def test_heartbeat_ops_state_machine(env, ctx):
    """待审批计划按剩余时间分派 pending/expiring/expired 三态。

    附数据卫生：组装时先跑 expire_stale——expired 计划转 EXPIRED 终态，
    不再进入催办清单（pending/expiring 才是催办对象）。"""
    _mk_pending_plan(env, expires_in_minutes=30, age_minutes=5)   # pending
    _mk_pending_plan(env, expires_in_minutes=3, age_minutes=12)    # expiring
    _mk_pending_plan(env, expires_in_minutes=-2, age_minutes=17)   # expired → 组装时转终态

    r = _call(env, "ops.integration.get_heartbeat_ops", {}, ctx)
    assert r["has_work"] is True
    rem = r["approval_reminders"]
    assert len(rem["pending"]) == 1 and rem["pending"][0]["state"] == "pending"
    assert len(rem["expiring_soon"]) == 1 and rem["expiring_soon"][0]["state"] == "expiring"
    # expired 已被 expire_stale 转终态，不再出现在催办清单
    assert rem["expired"] == [], "expired 应转 EXPIRED 终态而非继续催办"
    from app.db.models import ExecutionPlan

    assert (
        env.query(ExecutionPlan).filter(
            ExecutionPlan.id == f"hb--2-17", ExecutionPlan.status == "EXPIRED"
        ).count()
        == 1
    ), "过期计划应已落 EXPIRED 终态"
    plan = rem["expiring_soon"][0]
    assert plan["room_id"] == "!hb-room:example.com"
    assert plan["minutes_left"] <= 5
    assert "审批人" in r["instructions"] and "沉默" in r["instructions"]
    assert r["next_step"] == r["instructions"]


def test_heartbeat_ops_silent_when_clean(env, ctx):
    """无待审批、无异常 → has_work=False + 明确沉默指令（不发空消息）。"""
    r = _call(env, "ops.integration.get_heartbeat_ops", {}, ctx)
    assert r["has_work"] is False
    assert "沉默" in r["next_step"]


def test_pack_heartbeat_channel_carries_ops(env, ctx):
    """channel=heartbeat 的 pack 附带 heartbeat_ops 区块；普通渠道不带
    （控制 pack 体积）。"""
    _mk_pending_plan(env, expires_in_minutes=10, age_minutes=5)
    hb_pack = _call(
        env, "ops.integration.get_context_pack", {"agent_name": "t", "channel": "heartbeat"}, ctx
    )
    assert "heartbeat_ops" in hb_pack
    assert hb_pack["heartbeat_ops"]["approval_reminders"]["pending"], "待审批计划应出现"
    plain = _call(env, "ops.integration.get_context_pack", {"agent_name": "t2", "channel": "matrix"}, ctx)
    assert "heartbeat_ops" not in plain
    # 渠道不同 → revision 不同
    assert hb_pack["pack_revision"] != plain["pack_revision"]


# ──────────────────────────────────────────────────────────────
# 按次 env 开关（trace）的 agent 侧同步（2026-09-24）
# ──────────────────────────────────────────────────────────────


def test_service_update_flow_carries_env_toggle(env, ctx):
    """service-update 流程必须把「按次 env 开关」的用法带给 agent，
    并写清 restart 不生效 / 不粘滞两条语义（否则 agent 只会凭记忆猜）。"""
    r = _call(
        env, "ops.integration.get_flow_guide",
        {"flow_id": "service-update", "system_name": "crypto-trader"}, ctx,
    )
    ap = r["steps_template"]["SERVICE_CONTROL"]["parameters"]["action_parameters"]
    assert ap["control_action"] == "update"
    assert ap["system_name"] == "crypto-trader"
    # service_name 刻意不自动渲染（<SERVICE> 会指向前端服务，误导更新目标），
    # 由 agent 从 facts.systems[].services 取本次要更新的服务名
    assert "facts.systems[].services" in ap["service_name"]
    # targets 刻意不给 <TARGETS>（那是前端/环境级占位符，可能是未部署该服务的机器）
    assert "service_targets" in ap["targets"]
    assert isinstance(ap["env"], dict) and ap["env"], "更新流程必须示范 env 开关"
    joined = " ".join(r["hard_rules"])
    assert "restart" in joined and "service_env_flags" in joined


def test_service_update_flow_hardened_against_rediscovery(env, ctx):
    """服务更新流程必须把「直接按流程调用、不要再发现工具」写死在硬规则里。

    实测（2026-12-15 crypto-trader 09:22 run）：模型花了数分钟做
    tool_search x15 / tool_describe x7 / skill 读取 / 重复 get_context_pack /
    list_services / list_servers，才发出第一个 prepare_plan；一次只发一个服务
    的旧流程说明（单步 SERVICE_CONTROL）也会把多服务诉求引向多轮往返。
    """
    r = _call(
        env, "ops.integration.get_flow_guide",
        {"flow_id": "service-update", "system_name": "crypto-trader"}, ctx,
    )
    joined = "\n".join(r["hard_rules"])
    assert "不要先 tool_search/tool_describe" in r["steps"][0]["purpose"]
    assert "不要先 tool_search/tool_describe" in r["next_step"]
    # 发现工具与重复查事实被显式禁止
    assert "不要再 tool_search / tool_describe" in joined
    assert "list_services / list_servers" in joined
    # 多服务：一个计划多个 SERVICE_CONTROL step，dependencies 在 step 顶层
    assert "每个服务各建一个 SERVICE_CONTROL step" in joined
    assert "dependencies 与 step_key 同级" in joined
    assert "多个服务" in str(r["steps"][1]["args_hint"]["steps"])
    # environment 不能再写死默认 test
    assert "实际环境" in str(r["steps"][1]["args_hint"]["environment"])
    assert r["steps"][1]["args_hint"]["environment"] != "test"
    # 未登记开关名不得臆造；批准被拒是权限问题不是链路失败
    assert "不得自造变量名" in joined
    assert "临时授权不覆盖该环境" in joined
    # 异步受理只发一条、不 wait_job
    assert "不要 wait_job" in joined


def test_facts_expose_service_env_flags(env, ctx):
    """facts 暴露每个服务的按次开关名与默认值——变量名不得靠 agent 记忆。"""
    from app.db.models import Service

    env.add(Service(
        name="system", system_name="crypto-trader", display_name="系统",
        template_variables={"env_flags": {"SYSTEM_TRACE": "false"}},
    ))
    env.commit()
    pack = _call(env, "ops.integration.get_context_pack", {"agent_name": "t", "include_tools": False}, ctx)
    entry = [f for f in pack["facts"]["systems"] if f["name"] == "crypto-trader"][0]
    assert entry["service_env_flags"] == {"system": {"SYSTEM_TRACE": "false"}}
    # 未声明开关的服务不进表（不臆测）
    assert "crypto-trader-web" not in entry["service_env_flags"]


def test_lesson_trace_toggle_env_present(env, ctx):
    """教训库含 trace 按次注入条目，且随 pack 下发给 agent。"""
    lesson = [l for l in _builtin_lessons() if l["id"] == "L014"]
    assert lesson, "缺少 trace/env 按次注入的教训条目"
    assert "env" in lesson[0]["guidance"] and "restart" in lesson[0]["guidance"]
    pack = _call(env, "ops.integration.get_context_pack", {"agent_name": "t", "include_tools": False}, ctx)
    assert any(l["id"] == "L014" for l in pack["lessons"])


def test_lesson_failure_receipt_before_rebuild(env, ctx):
    """计划失败后必须先回报再重建（L015），且禁令要进 pack 硬规则。

    2026-11-16 事故（计划 e4a46a04…，工单 277BC5BC）：上传步骤因 targets 缺失失败，
    附件其实已入库、房间却零输出，agent 直接换个计划重跑，操作人员无法判断上一次是否需要善后。
    """
    lesson = [l for l in _builtin_lessons() if l["id"] == "L015"]
    assert lesson, "缺少「失败先回报再重建」的教训条目"
    assert lesson[0]["severity"] == "critical"
    assert "reply_template" in lesson[0]["guidance"]
    pack = _call(env, "ops.integration.get_context_pack", {"agent_name": "t", "include_tools": False}, ctx)
    assert any(l["id"] == "L015" for l in pack["lessons"])
    forbidden = pack["capabilities"]["forbidden"]
    assert any("静默重建重跑" in rule for rule in forbidden), forbidden


def test_pack_revision_changes_with_env_flags(env, ctx):
    """env_flags 变更必须改变 pack_revision——否则 agent 缓存不失效，
    仍按旧事实（不知道开关名/默认值）执行。"""
    from app.db.models import Service

    before = _call(env, "ops.integration.get_context_pack", {"agent_name": "t", "include_tools": False}, ctx)["pack_revision"]
    svc = env.query(Service).filter_by(name="crypto-trader-web").first()
    svc.template_variables = dict(svc.template_variables or {}, env_flags={"SYSTEM_TRACE": "false"})
    env.commit()
    after = _call(env, "ops.integration.get_context_pack", {"agent_name": "t", "include_tools": False}, ctx)["pack_revision"]
    assert before != after


def test_facts_expose_service_targets(env, ctx):
    """facts 暴露服务级目标服务器（servers_by_env）——SERVICE_CONTROL targets 的权威来源。"""
    from app.db.models import Service

    svc = env.query(Service).filter_by(name="crypto-trader-web").first()
    svc.template_variables = dict(
        svc.template_variables or {},
        servers_by_env={"test": ["cc-test2"], "prod": [{"id": "prod-1"}]},
    )
    env.commit()
    pack = _call(env, "ops.integration.get_context_pack", {"agent_name": "t", "include_tools": False}, ctx)
    entry = [f for f in pack["facts"]["systems"] if f["name"] == "crypto-trader"][0]
    # 字符串与 dict 两种历史写法都规范化成 ID 列表
    assert entry["service_targets"]["crypto-trader-web"] == {"test": ["cc-test2"], "prod": ["prod-1"]}


def test_flow_guide_targets_render_from_string_servers(env, ctx):
    """<TARGETS> 必须能解析字符串写法。

    SystemEnvironment.servers 的历史写法是字符串列表；早期只认 dict 条目，
    导致 <TARGETS> 在真实库上永远渲染不出来（agent 拿到字面量占位符）。
    """
    from app.db.models import Service, SystemEnvironment

    svc = env.query(Service).filter_by(name="crypto-trader-web").first()
    svc.servers = []
    svc.template_variables = {"deploy_path": "/data/web", "update_script": "./www.sh"}
    env.add(SystemEnvironment(system_name="crypto-trader", name="test", servers=["cc-test1", "cc-test2"]))
    env.commit()
    r = _call(
        env, "ops.integration.get_flow_guide",
        {"flow_id": "frontend-release", "system_name": "crypto-trader"}, ctx,
    )
    ap = r["steps_template"]["SERVICE_CONTROL"]["parameters"]["action_parameters"]
    assert ap["targets"] == ["cc-test1", "cc-test2"]


def test_flow_guide_targets_prefer_service_servers_by_env(env, ctx):
    """服务级 servers_by_env[test] 优先于系统级环境并集——避免把服务推到未部署它的机器。"""
    from app.db.models import Service, SystemEnvironment

    svc = env.query(Service).filter_by(name="crypto-trader-web").first()
    svc.servers = []
    svc.template_variables = {"deploy_path": "/data/web", "servers_by_env": {"test": ["cc-test2"]}}
    env.add(SystemEnvironment(system_name="crypto-trader", name="test", servers=["cc-test1", "cc-test2"]))
    env.commit()
    r = _call(
        env, "ops.integration.get_flow_guide",
        {"flow_id": "frontend-release", "system_name": "crypto-trader"}, ctx,
    )
    ap = r["steps_template"]["SERVICE_CONTROL"]["parameters"]["action_parameters"]
    assert ap["targets"] == ["cc-test2"]


def test_pack_forbids_second_room_message(env, ctx):
    """回执纪律必须是 pack 硬规则：agent 规划轮次时读的是 capabilities.forbidden。

    实测（2026-09-28 计划 c3ec57e7…）：prepare_plan 的 next_step 已写「这是唯一需要播报的
    消息」，但 pack 硬规则里没有这条，agent 发完固定回执后又自组一条含 目标机/步骤参数/
    关键点 的消息——表现为「又回退到全部返回」。此处把纪律钉在 agent 真正读的层。
    """
    pack = _call(
        env, "ops.integration.get_context_pack",
        {"agent_name": "t", "include_tools": False}, ctx,
    )
    forbidden = pack["capabilities"]["forbidden"]
    assert any("房间只发 reply_template" in rule for rule in forbidden), forbidden


def test_flow_guides_require_single_room_receipt(env, ctx):
    """每条含 (matrix 回复) 步骤的流程都要写明「房间只发这一条」；service-update 另有硬规则。"""
    for flow_id in ("service-update", "service-restart", "frontend-release"):
        guide = _call(env, "ops.integration.get_flow_guide", {"flow_id": flow_id}, ctx)
        reply_steps = [s for s in guide["steps"] if s.get("tool") == "(matrix 回复)"]
        assert reply_steps, flow_id
        assert all("房间只发这一条" in str(s.get("purpose")) for s in reply_steps), flow_id
    su = _call(env, "ops.integration.get_flow_guide", {"flow_id": "service-update"}, ctx)
    assert any("回执即房间唯一消息" in rule for rule in su["hard_rules"]), su["hard_rules"]


def test_prepare_and_execute_step_discipline(env, ctx):
    """prepare/execute 返回的 next_step 必须点名「不要再补发第二条」。"""
    import inspect

    from app.services.tool_adapters import approval_tools

    for fn in (approval_tools.approval_prepare_plan,
               approval_tools.approval_prepare_service_control,
               approval_tools.approval_execute,
               # execute_plan 的 next_step 由结果/受理两个 helper 生成（同步返回与后台 job.result 共用）
               approval_tools._approval_execution_result,
               approval_tools._approval_execution_accepted):
        src = inspect.getsource(fn)
        assert "唯一消息" in src or "唯一回报" in src, fn.__name__
        assert "第二条" in src, fn.__name__
