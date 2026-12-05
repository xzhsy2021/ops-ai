"""Tests for compose 服务 env 开关（trace 启动）需求（2026-09-23）。

覆盖三类入口的 env 透传与渲染：
- MCP 工具 ops.update_service_runtime / ops.start_service 暴露 env/compose_args
  并透传给 _execute_service_control（trace 启动的 agent 入口）。
- env/compose_args 入参轻校验（类型错误报 ValueError）。
- pipeline.steps._env_prefix 渲染语义（dict→前缀；空/非 dict→空串；值引号包裹）。
默认语义：不传 env = 不设置任何变量（"默认不带该变量即为 false"）。
"""
import pytest

from app.pipeline.steps import _env_prefix as step_env_prefix
from app.services.tool_adapters.server_tools import _parse_env_tool_args, _resolve_service_control_command as _resolve


def _tool(name: str):
    from app.services.tool_registry import registry

    return registry.get(name).handler


# ── 工具层透传 ──

def test_update_service_runtime_forwards_env_and_args(monkeypatch):
    """update 工具把 env/compose_args 透传给 _execute_service_control。"""
    from app.services.tool_adapters import server_tools

    captured = {}

    def fake_exec(server_key, system, service, action, ctx, db, **kwargs):
        captured["action"] = action
        captured.update(kwargs)
        return {"success": True}

    monkeypatch.setattr(server_tools, "_execute_service_control", fake_exec)
    handler = _tool("ops.update_service_runtime")
    result = handler({
        "server": "s1", "system": "crypto-trader", "service": "transaction",
        "confirm_text": "UPDATE s1/transaction",
        "env": {"TRANSACTION_TRACE": "true"},
        "compose_args": ["--force-recreate"],
    }, None, None)
    assert result["ok"] is True
    assert captured["action"] == "update"
    assert captured["env"] == {"TRANSACTION_TRACE": "true"}
    assert captured["compose_args"] == ["--force-recreate"]


def test_start_service_forwards_env(monkeypatch):
    """start 工具同样透传 env（up -d 容器创建期生效）。"""
    from app.services.tool_adapters import server_tools

    captured = {}

    def fake_exec(server_key, system, service, action, ctx, db, **kwargs):
        captured["action"] = action
        captured.update(kwargs)
        return {"success": True}

    monkeypatch.setattr(server_tools, "_execute_service_control", fake_exec)
    handler = _tool("ops.start_service")
    result = handler({
        "server": "s1", "system": "crypto-trader", "service": "system",
        "confirm_text": "START s1/system",
        "env": {"SYSTEM_TRACE": "true"},
    }, None, None)
    assert result["ok"] is True
    assert captured["action"] == "start"
    assert captured["env"] == {"SYSTEM_TRACE": "true"}
    assert captured["compose_args"] is None


def test_update_service_runtime_without_env_defaults_none(monkeypatch):
    """不传 env/compose_args 时保持 None——命令不带任何变量前缀（默认 false 语义）。"""
    from app.services.tool_adapters import server_tools

    captured = {}

    def fake_exec(server_key, system, service, action, ctx, db, **kwargs):
        captured.update(kwargs)
        return {"success": True}

    monkeypatch.setattr(server_tools, "_execute_service_control", fake_exec)
    handler = _tool("ops.update_service_runtime")
    result = handler({
        "server": "s1", "system": "crypto-trader", "service": "transaction",
        "confirm_text": "UPDATE s1/transaction",
    }, None, None)
    assert result["ok"] is True
    assert captured["env"] is None
    assert captured["compose_args"] is None


# ── 显式 update_command（复合命令）的 env 覆盖 ──

_CRYPTO_SYSTEM_CMD = (
    "docker compose -f docker-compose.yml pull system && "
    "SYSTEM_TRACE_BAKED=true docker compose --env-file .env -f docker-compose.yml up -d --force-recreate system"
)


def test_explicit_compound_command_env_covers_all_segments():
    """显式复合命令（pull && up）+ env：用 export 前缀，变量对 up 段同样生效。"""
    cfg = {
        "template": "generic_backend_direct",
        "template_variables": {
            "compose_dir": "/data/crypto-trader",
            "update_command": _CRYPTO_SYSTEM_CMD,
        },
    }
    cmd = _resolve(cfg, "update", env={"SYSTEM_TRACE": "true"})
    assert cmd.startswith("export SYSTEM_TRACE=true;")
    assert "docker compose -f docker-compose.yml pull system &&" in cmd
    assert "up -d --force-recreate system" in cmd
    # 内联前缀形式会只污染第一段——不允许再出现
    assert not cmd.startswith("SYSTEM_TRACE=true docker")


def test_explicit_compound_command_without_env_unchanged():
    """显式复合命令不带 env：原样返回（回归）。"""
    cfg = {
        "template": "generic_backend_direct",
        "template_variables": {"compose_dir": "/data/x", "update_command": _CRYPTO_SYSTEM_CMD},
    }
    cmd = _resolve(cfg, "update")
    assert cmd == _CRYPTO_SYSTEM_CMD


def test_explicit_simple_command_env_keeps_inline_prefix():
    """显式简单命令 + env：维持内联前缀（不引入多余 export）。"""
    cfg = {
        "template": "custom",
        "template_variables": {"update_command": "docker compose up -d system"},
    }
    cmd = _resolve(cfg, "update", env={"SYSTEM_TRACE": "true"})
    assert cmd == "SYSTEM_TRACE=true docker compose up -d system"


def test_has_top_level_chain_quote_aware():
    """引号内的 && 不算复合；引号外才算。"""
    from app.services.tool_adapters.server_tools import _has_top_level_chain

    assert _has_top_level_chain("docker compose pull a && docker compose up a") is True
    assert _has_top_level_chain("sh -c 'echo a && echo b'") is False
    assert _has_top_level_chain('pm2 reload "x|y"') is False
    assert _has_top_level_chain("./updatebin.sh") is False
    assert _has_top_level_chain("a; b") is True


# ── 入参校验 ──

def test_parse_env_tool_args_coerces_and_validates():
    env, args = _parse_env_tool_args({"env": {"A": 1}, "compose_args": ["--x"]})
    assert env == {"A": "1"}
    assert args == ["--x"]

    env, args = _parse_env_tool_args({})
    assert env is None and args is None

    env, args = _parse_env_tool_args({"env": {}})
    assert env is None and args is None

    with pytest.raises(ValueError):
        _parse_env_tool_args({"env": "SYSTEM_TRACE=true"})

    with pytest.raises(ValueError):
        _parse_env_tool_args({"compose_args": "--force-recreate"})


# ── steps 渲染 ──

def test_step_env_prefix_semantics():
    """steps._env_prefix 与 server_tools 同口径。"""
    assert step_env_prefix({"TRANSACTION_TRACE": "true"}) == "TRANSACTION_TRACE=true "
    assert step_env_prefix({"M": "a b"}) == "M='a b' "
    assert step_env_prefix(None) == ""
    assert step_env_prefix({}) == ""
    assert step_env_prefix("SYSTEM_TRACE=true") == ""


def test_registered_schemas_expose_env_and_args():
    """两个工具的 input_schema 都声明 env/compose_args（agent 能看到参数）。"""
    from app.services.tool_registry import registry

    for name in ("ops.update_service_runtime", "ops.start_service"):
        schema = registry.get(name).input_schema
        assert "env" in schema["properties"], name
        assert "compose_args" in schema["properties"], name


# ── 审批卡片与计划指纹对 env 的覆盖（2026-09-24） ──


def test_step_approval_details_surfaces_env_from_nested_parameters():
    """SERVICE_CONTROL 审批明细必须暴露按次 env（含 action_parameters 嵌套两级读取），
    否则审批人批准的字面内容与实际执行不一致。"""
    from app.services.execution_plan import step_approval_details

    nested = step_approval_details("SERVICE_CONTROL", {
        "action_parameters": {"env": {"SYSTEM_TRACE": "true"}, "control_action": "update", "service_name": "system"},
        "targets": ["43.106.8.111-量化测试 - 2"],
    })
    assert nested["env"] == {"SYSTEM_TRACE": "true"}
    assert nested["control_action"] == "update"
    assert nested["service_name"] == "system"
    assert nested["targets"] == ["43.106.8.111-量化测试 - 2"]

    top = step_approval_details("SERVICE_CONTROL", {
        "control_action": "update", "service": "transaction",
        "env": {"TRANSACTION_TRACE": "true"},
    })
    assert top["env"] == {"TRANSACTION_TRACE": "true"}
    assert top["service_name"] == "transaction"
    assert top["targets"] == []


def test_step_approval_details_without_env_is_empty():
    """不带 env 的更新：明细里 env 为空对象（默认 false 语义，不臆造变量）。"""
    from app.services.execution_plan import step_approval_details

    details = step_approval_details("SERVICE_CONTROL", {"control_action": "restart", "service_name": "system"})
    assert details["env"] == {}
    assert details["compose_args"] == []


def test_plan_digest_binds_env(tmp_path):
    """计划指纹必须覆盖 env——审批后篡改注入变量会导致 digest 不同（被 consume 拦下）。"""
    from app.services.execution_plan import compute_plan_digest

    base = dict(
        room_id="!room:example.com",
        request_event_id="$evt",
        content_sha256="a" * 64,
        system_name="crypto-trader",
        service_name="system",
        environment="test",
        targets=["43.106.8.111-量化测试 - 2"],
    )
    steps_on = [{
        "step_key": "s1", "action_type": "SERVICE_CONTROL",
        "parameters": {"action_parameters": {"control_action": "update", "env": {"SYSTEM_TRACE": "true"}}},
        "dependencies": [],
    }]
    steps_off = [{
        "step_key": "s1", "action_type": "SERVICE_CONTROL",
        "parameters": {"action_parameters": {"control_action": "update"}},
        "dependencies": [],
    }]
    assert compute_plan_digest(**base, steps=steps_on) != compute_plan_digest(**base, steps=steps_off)
    assert compute_plan_digest(**base, steps=steps_on) == compute_plan_digest(**base, steps=steps_on)
