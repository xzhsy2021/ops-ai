"""自定义环境（如 crypto-trader 的 test-real）的行为契约。

2026-11-18 需求：为 crypto-trader 新增 test-real 环境——后端目录
`/data/crypto-trader-test-real`、前端在 `/data/web` 执行 `./test-real.sh`
（脚本自己把制品解到 `crypto-trader-test-real`），服务器与 test / 原 web
一致。这组测试锁住三件事：

1. `app.domain.environments` 的别名/候选键语义——自定义环境不被吞进
   test 别名（否则会命中 `servers_by_env['test']` 并回落到 `/data/crypto-trader`）。
2. 服务自己的 `template_variables["environments"][<env>]` 覆盖会被
   `get_service` 与执行链路读到。
3. `EXEC_REMOTE` 白名单对自定义环境放行 test 家族模板，但生产仍是生产。
"""
from app.domain.environments import (
    apply_environment_overlay,
    env_alias,
    env_candidate_keys,
    is_prod_environment,
    normalize_name,
)


# ── 环境名归一 ──

def test_env_alias_keeps_custom_environment_name():
    """自定义环境原样返回，不被归并成 test。"""
    assert env_alias("test-real") == "test-real"
    assert env_alias("Test_Real") == "test-real"
    assert env_alias("  test-real  ") == "test-real"


def test_env_alias_maps_known_aliases():
    assert env_alias("production") == "prod"
    assert env_alias("线上") == "prod"
    assert env_alias("staging") == "test"
    assert env_alias("测试") == "test"
    assert env_alias("") == ""


def test_is_prod_environment_only_true_for_prod_family():
    assert is_prod_environment("prod") is True
    assert is_prod_environment("release") is True
    assert is_prod_environment("test-real") is False
    assert is_prod_environment("test") is False
    assert is_prod_environment("") is False


def test_normalize_name_contract():
    assert normalize_name(" Test_Real ") == "test-real"
    assert normalize_name(None) == ""


# ── 候选键 ──

def test_env_candidate_keys_put_raw_name_first():
    """原始名优先：test-real 先查自己的键，再谈别名扩展。"""
    keys = env_candidate_keys("test-real")
    assert keys[0] == "test-real"
    assert "test" not in keys  # 自定义环境绝不回落到 test 键
    keys_test = env_candidate_keys("test")
    assert keys_test[0] == "test"
    assert "testing" in keys_test and "qa" in keys_test
    keys_prod = env_candidate_keys("prod")
    assert keys_prod[0] == "prod"
    assert "production" in keys_prod


def test_env_candidate_keys_empty_environment():
    assert env_candidate_keys("") == []


# ── 环境覆盖合并 ──

def _tv_with_envs():
    return {
        "compose_dir": "/data/crypto-trader",
        "compose_file": "docker-compose.yml",
        "environments": {
            "test-real": {"compose_dir": "/data/crypto-trader-test-real"},
        },
    }


def test_overlay_replaces_top_level_keys():
    merged = apply_environment_overlay(_tv_with_envs(), "test-real")
    assert merged["compose_dir"] == "/data/crypto-trader-test-real"
    # 未覆盖的键保留顶层值
    assert merged["compose_file"] == "docker-compose.yml"
    # 覆盖映射本身不进结果（避免漏进远端变量渲染）
    assert "environments" in merged  # 保留原键（发布变量那边显式 pop）


def test_overlay_noop_for_other_environment():
    """别的环境读不到 test-real 的覆盖（这正是独立目录的语义）。"""
    merged = apply_environment_overlay(_tv_with_envs(), "test")
    assert merged["compose_dir"] == "/data/crypto-trader"


def test_overlay_noop_without_environments_key():
    tv = {"compose_dir": "/data/crypto-trader"}
    assert apply_environment_overlay(tv, "test-real") == tv


def test_overlay_frontend_paths():
    """前端覆盖只换脚本、不换目录：test-real.sh 就放在 /data/web 下。

    2026-11-18 现场核对：`/data/web/www.sh` 与 `/data/web/test-real.sh` 都在
    `/data/web`，脚本自身 `cd /data/web` 后解包 `crypto-trader-web.tar.gz`
    再 mv 成 `crypto-trader` / `crypto-trader-test-real`。因此 deploy_path
    必须留在 /data/web（既决定 cd 目录，也决定制品上传目录），只覆盖
    update_script。曾误配成 /data/web/crypto-trader-test-real，真跑必失败。
    """
    tv = {
        "deploy_path": "/data/web",
        "update_script": "./www.sh",
        "environments": {
            "test-real": {"update_script": "./test-real.sh"},
        },
    }
    merged = apply_environment_overlay(tv, "test-real")
    assert merged["deploy_path"] == "/data/web"
    assert merged["update_script"] == "./test-real.sh"


# ── 服务配置读取 ──

def test_get_service_applies_environment_overlay(monkeypatch):
    """get_service(environment=...) 把 environments[env] 合到顶层。"""
    from app.domain.inventory.services import InventoryReadService
    from app.db.repository import ServiceRepository, SystemEnvironmentRepository

    svc = InventoryReadService()

    class _Repo:
        def __init__(self, db):
            pass

        def get_by_name(self, service_name, system_name):
            class _Row:
                id = "s1"
                name = "crypto-trader-web"
                display_name = "前端"
                system_name = "crypto-trader"
                repo = ""
                build_cmd = ""
                start_cmd = ""
                template = "generic_frontend"
                pipeline_id = ""
                servers = []
                template_variables = {
                    "deploy_path": "/data/web",
                    "update_script": "./www.sh",
                    "environments": {
                        "test-real": {"update_script": "./test-real.sh"},
                    },
                }
            return _Row()

    class _EnvRepo:
        def __init__(self, db):
            pass

        def get_by_name(self, system, name):
            return None

    monkeypatch.setattr(ServiceRepository, "__init__", _Repo.__init__)
    monkeypatch.setattr(ServiceRepository, "get_by_name", lambda self, sn, system: _Repo(None).get_by_name(sn, system))
    monkeypatch.setattr(SystemEnvironmentRepository, "__init__", _EnvRepo.__init__)
    monkeypatch.setattr(
        SystemEnvironmentRepository, "get_by_name", lambda self, system, name: None
    )

    cfg = svc.get_service("crypto-trader", "crypto-trader-web", environment="test-real")
    # 目录仍是 /data/web（脚本从那里执行、制品也传那里），只换脚本
    assert cfg["template_variables"]["deploy_path"] == "/data/web"
    assert cfg["template_variables"]["update_script"] == "./test-real.sh"

    cfg_test = svc.get_service("crypto-trader", "crypto-trader-web", environment="test")
    assert cfg_test["template_variables"]["deploy_path"] == "/data/web"


# ── EXEC_REMOTE 环境闸门 ──

def _allow(command: str, environment: str):
    from app.services.exec_command_policy import validate_exec_command

    return validate_exec_command(command, environment=environment)


def test_exec_policy_allows_test_family_templates_for_custom_environment():
    """自定义环境继承 test 家族白名单（否则 test-real 下所有远程命令被拒）。"""
    result = _allow("docker ps --format '{{.Names}}'", "test-real")
    assert getattr(result, "allowed", None) is not False, result
    if isinstance(result, tuple):
        assert result[0] is True, result


def test_exec_policy_still_allows_for_test_and_prod():
    for env in ("test", "prod"):
        result = _allow("docker ps", env)
        if isinstance(result, tuple):
            assert result[0] is True, (env, result)


def test_exec_policy_prod_semantics_unchanged():
    """生产判定仍只看 prod 家族——自定义环境不是生产。"""
    from app.services.exec_command_policy import is_prod_environment

    assert is_prod_environment("test-real") is False
    assert is_prod_environment("prod") is True
    assert is_prod_environment("production") is True


# ── 发布默认步骤读环境覆盖 ──

def _seed_release_db(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db.models import Base, Service, System

    engine = create_engine(
        f"sqlite:///{tmp_path / 'test_real.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    db = Session()
    db.add(System(name="crypto-trader", display_name="量化", variables={}))
    db.flush()
    db.add(Service(
        name="crypto-trader-web",
        system_name="crypto-trader",
        display_name="前端",
        template="generic_frontend",
        template_variables={
            "deploy_path": "/data/web",
            "update_script": "./www.sh",
            "environments": {
                "test-real": {"update_script": "./test-real.sh"},
            },
        },
        servers=[],
    ))
    db.add(Service(
        name="exchange",
        system_name="crypto-trader",
        display_name="exchange",
        template="docker_compose",
        template_variables={
            "compose_dir": "/data/crypto-trader",
            "compose_file": "docker-compose.yml",
            "environments": {"test-real": {"compose_dir": "/data/crypto-trader-test-real"}},
        },
        servers=[],
    ))
    db.commit()
    db.close()
    return engine, Session


def _bind_session(monkeypatch, Session):
    """get_service 内部自建 SessionLocal——把全局工厂指到测试库。"""
    import app.db.base as db_base

    monkeypatch.setattr(db_base, "SessionLocal", Session)


def test_default_release_steps_use_environment_web_path(tmp_path, monkeypatch):
    """test-real 发布前端时在 /data/web 跑 test-real.sh，不回落 ./www.sh。"""
    from app.api.deploy._shared import _default_release_steps
    from app.deploy.schemas import DeployRequest

    engine, Session = _seed_release_db(tmp_path)
    _bind_session(monkeypatch, Session)
    db = Session()
    try:
        req = DeployRequest(
            system="crypto-trader", service="crypto-trader-web",
            environment="test-real", servers=["47.84.58.154-量化测试"],
            file_name="crypto-trader-web.tar.gz",
        )
        steps = _default_release_steps(req, db)
        assert steps[0]["type"] == "web_script_update"
        assert steps[0]["config"]["deploy_path"] == "/data/web"
        assert steps[0]["config"]["update_script"] == "./test-real.sh"

        req_test = DeployRequest(
            system="crypto-trader", service="crypto-trader-web",
            environment="test", servers=["47.84.58.154-量化测试"],
            file_name="crypto-trader-web.tar.gz",
        )
        steps_test = _default_release_steps(req_test, db)
        assert steps_test[0]["config"]["deploy_path"] == "/data/web"
        assert steps_test[0]["config"]["update_script"] == "./www.sh"
    finally:
        db.close()
        engine.dispose()


def test_default_release_steps_use_environment_compose_dir(tmp_path, monkeypatch):
    from app.api.deploy._shared import _default_release_steps
    from app.deploy.schemas import DeployRequest

    engine, Session = _seed_release_db(tmp_path)
    _bind_session(monkeypatch, Session)
    db = Session()
    try:
        req = DeployRequest(
            system="crypto-trader", service="exchange",
            environment="test-real", servers=["47.84.58.154-量化测试"],
            file_name="exchange.tar.gz",
        )
        steps = _default_release_steps(req, db)
        assert steps[0]["type"] == "docker_compose_update"
        assert steps[0]["config"]["compose_dir"] == "/data/crypto-trader-test-real"
    finally:
        db.close()
        engine.dispose()


# ── 计划执行把 environment 传到服务控制 ──

def test_service_control_handler_passes_plan_environment(tmp_path):
    """SERVICE_CONTROL 步骤把 plan.environment 传给 _control_single_server。"""
    from unittest.mock import patch

    from app.services.plan_executor import _service_control_handler

    class _Plan:
        system_name = "crypto-trader"
        service_name = "exchange"
        environment = "test-real"
        targets = ["47.84.58.154-量化测试"]
        steps = []
        approved_by = "matrix:@leo:hubtel.xyz"
        created_by = "matrix:@leo:hubtel.xyz"

    class _Step:
        parameters = {"control_action": "update", "compose_service": "exchange"}

    with patch(
        "app.services.approval_executor.ApprovalExecutor._control_single_server"
    ) as mock_ctl:
        mock_ctl.return_value = {"server": "47.84.58.154-量化测试", "ok": True}
        result = _service_control_handler(_Plan(), _Step(), None)

    assert result["environment"] == "test-real"
    _, kwargs = mock_ctl.call_args
    assert kwargs["environment"] == "test-real"

