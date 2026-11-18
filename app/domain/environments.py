"""环境名归一化与候选键（唯一实现）。

新增自定义环境（如 `test-real`）时，各处都需要回答同一个问题：
"这个环境名对应哪些配置键 / 属于测试还是生产语义"。此前
`app/api/deploy/_shared.py`、`app/deploy/preflight.py`、
`app/services/release_plan.py` 各存一份别名表，语义漂移过（2026-11-18
给 crypto-trader 加 test-real 时发现）。本模块收口"环境名 → 语义"这一层，
配置键解析统一走 :func:`env_candidate_keys`。

`app/deploy/preflight.py` 与 `app/services/release_plan.py` 仍保留自己的
别名副本：前者多出 `dev/development/local/开发 → dev`、`预发 → test` 的
细化语义，后者只认 PROD_ENVS，合并会改变既有判定，故暂不动。

刻意不做的事：不把自定义环境映射进 test/prod 别名词表——`test-real`
若被当成 test，会命中 `servers_by_env['test']` 并把部署路径回落到
`/data/crypto-trader`，与"独立目录/独立脚本"的诉求冲突。
"""
from __future__ import annotations

from typing import Any, List

PROD_ALIASES = frozenset({"prod", "production", "online", "release", "live", "线上", "生产"})
TEST_ALIASES = frozenset({"test", "testing", "qa", "stage", "staging", "uat", "dev", "测试"})


def normalize_name(value: Any) -> str:
    """环境/服务名的规范形：去空白、小写、下划线转连字符。"""
    return str(value or "").strip().lower().replace("_", "-")


def env_alias(value: Any) -> str:
    """把环境名归一到 `prod` / `test` / 自身规范形（自定义环境原样返回）。"""
    val = normalize_name(value)
    if val in PROD_ALIASES:
        return "prod"
    if val in TEST_ALIASES:
        return "test"
    return val


def is_prod_environment(value: Any) -> bool:
    """宽松的生产判定（只认生产语义，`test-real` 属非生产）。"""
    return env_alias(value) == "prod"


def env_candidate_keys(environment: Any) -> List[str]:
    """环境在配置映射里的候选键，按优先级排列。

    原始名优先（`test-real` 命中自己的键），其后是归一别名与别名扩展
    （`testing`/`qa`/… 这类历史写法），保证既有配置继续生效。
    """
    raw = str(environment or "").strip()
    alias = env_alias(raw)
    keys: List[str] = []
    for key in (raw, alias):
        if key and key not in keys:
            keys.append(key)
    if alias == "prod":
        extra = ("production", "online")
    elif alias == "test":
        extra = ("testing", "qa", "stage", "staging", "uat", "dev")
    else:
        extra = ()
    for key in extra:
        if key not in keys:
            keys.append(key)
    return keys


def apply_environment_overlay(template_variables: Any, environment: Any) -> dict:
    """把 `template_variables["environments"][<env>]` 覆盖到顶层键上。

    `_service_topology` 早就会读这份环境覆盖，但执行链路（服务控制、
    默认发布步骤）只读顶层键，导致"环境级目录/脚本"配了也不生效。统一在
    这里做一次浅覆盖：命中的环境块字段优先，其余保留顶层值。
    """
    tv = dict(template_variables or {}) if isinstance(template_variables, dict) else {}
    env_map = tv.get("environments")
    if not isinstance(env_map, dict) or not env_map:
        return tv
    overlay: Any = None
    for key in env_candidate_keys(environment):
        candidate = env_map.get(key)
        if isinstance(candidate, dict):
            overlay = candidate
            break
    if not isinstance(overlay, dict):
        return tv
    merged = dict(tv)
    for key, value in overlay.items():
        if key == "environments":
            continue
        merged[key] = value
    return merged
