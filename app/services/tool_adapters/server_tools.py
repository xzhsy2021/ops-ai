from __future__ import annotations

import json
import shlex
from fastapi import HTTPException

from config_manager import get_server_by_name, resolve_server
from app.domain.inventory.services import InventoryReadService
from app.services.tool_registry import registry

_MAX_LINES = 300
_inventory = InventoryReadService()


def get_service_config(params: dict, ctx, db):
    system = params.get("system", "")
    service = params.get("service", "")
    # 环境级覆盖（2026-11-18）：同一服务在不同环境可能有不同目录/脚本
    # （crypto-trader 的 test-real：后端 /data/crypto-trader-test-real，
    # 前端仍在 /data/web 但换跑 ./test-real.sh）。不传 environment 等价旧行为。
    environment = str(params.get("environment") or "").strip()
    try:
        config = _inventory.get_service(system, service, environment=environment) or {}
    except Exception:
        config = {}
    if not config:
        return {"found": False, "system": system, "service": service}
    config = dict(config)
    config["found"] = True
    return config


def _resolve_server_or_404(server_key: str):
    """Resolve a server by name / host / full UUID / short UUID prefix.

    Returns the decrypted server dict. Raises 404 with a helpful hint
    when nothing matches.
    """
    if not server_key:
        raise HTTPException(status_code=404, detail="Server not found: <empty>")
    srv = resolve_server(server_key)
    if not srv:
        # Friendly hint: surface a couple of nearby names so callers can
        # recover from typos without spelunking through the inventory.
        hint = ""
        try:
            from config_manager import get_all_servers
            all_servers = get_all_servers() or []
            sample = [s.get("name") for s in all_servers[:5] if s.get("name")]
            if sample:
                hint = f" Sample names: {', '.join(sample)}."
        except Exception:
            pass
        raise HTTPException(
            status_code=404,
            detail=f"Server not found: {server_key}. "
                   f"Pass a server name, host, full UUID, or short UUID prefix.{hint}",
        )
    return srv


def _connect(server_key: str):
    """Connect to a server, accepting name / host / full UUID / short UUID prefix.

    Backward compatible: the previous signature accepted only a server name
    via ``get_server_by_name``. We now try multiple identifiers so that Path
    B (single-shot probes) stays usable as a fallback when callers pass the
    UUID returned by ``/api/v2/servers``.
    """
    srv = _resolve_server_or_404(server_key)
    from ssh_client import create_ssh_client
    ssh = create_ssh_client(srv)
    ssh.connect()
    return ssh, srv


# 服务目录在服务编辑页保存后落在 template_variables 里，且不同模板用不同键名。
# 顺序 = 从最具体到最宽泛，取第一个命中的；顶层字段优先于 template_variables，
# 以兼容旧数据：
#   service_dir  后端服务目录（generic_backend_direct / generic_backend_bluegreen）
#   deploy_path  前端 / Web 发布目录（generic_frontend）
#   compose_dir  docker-compose 项目目录（docker_compose）
#   bg_base_dir  蓝绿部署基目录，其下才是 bg_dirs 各子目录（dovo-pak/bgd/tha/...）
# 只认前两个键时，crypto-docker-compose、puller-kline/query/snapshot/trade 以及
# 全部 dovo-* 共 10 个服务会误报「Service directory is not configured」。
_SERVICE_DIR_KEYS = ("service_dir", "deploy_path", "compose_dir", "bg_base_dir")


def _service_dir(system: str, service: str, ctx, db) -> str:
    cfg = get_service_config({"system": system, "service": service}, ctx, db)
    if not cfg.get("found"):
        raise HTTPException(status_code=404, detail="Service config not found")
    # 服务目录并不在配置字典顶层，而是嵌套在 template_variables 里
    # （见 InventoryReadService.get_service）。只读顶层会让每个按 UI 配置的服务都
    # 误报 "Service directory is not configured"（例如前端服务 crypto-trader-web
    # 配了 deploy_path=/data/web）。本文件 tail_service_log 早已按
    # template_variables 取值，这里补齐同一口径，并按 _SERVICE_DIR_KEYS 覆盖
    # 各模板的目录键名。
    template_vars = cfg.get("template_variables") or {}
    path = ""
    for key in _SERVICE_DIR_KEYS:
        path = cfg.get(key) or template_vars.get(key) or ""
        if path:
            break
    if not path:
        raise HTTPException(status_code=400, detail="Service directory is not configured")
    return str(path).rstrip("/")


def _safe_child_path(base: str, path: str) -> str:
    path = (path or "").strip()
    if not path or path == ".":
        return base
    if path.startswith("/"):
        if not (path == base or path.startswith(base.rstrip("/") + "/")):
            raise HTTPException(status_code=400, detail="Path must stay under the service directory")
        return path
    return base.rstrip("/") + "/" + path.lstrip("/")


@registry.register(
    name="ops.check_disk",
    description="查看服务器磁盘使用情况，只执行安全只读 df 命令。",
    scopes=["ops:read", "server:read"],
    risk="medium",
    category="server_read",
    data_sensitivity="sensitive",
    input_schema={
        "type": "object",
        "properties": {"server": {"type": "string"}, "path": {"type": "string"}},
        "required": ["server"],
        "additionalProperties": False,
    },
)
def check_disk(args, ctx, db):
    ssh, _ = _connect(args.get("server"))
    try:
        path = args.get("path") or "/"
        code, out, err = ssh.exec(f"df -h {shlex.quote(path)}", timeout=15)
        return {"server": args.get("server"), "path": path, "exit_code": code, "stdout": out, "stderr": err}
    finally:
        ssh.close()


@registry.register(
    name="ops.check_process",
    description="按服务配置中的进程关键字查看进程。",
    scopes=["ops:read", "server:read"],
    risk="medium",
    category="server_read",
    data_sensitivity="sensitive",
    input_schema={
        "type": "object",
        "properties": {"server": {"type": "string"}, "system": {"type": "string"}, "service": {"type": "string"}},
        "required": ["server", "system", "service"],
        "additionalProperties": False,
    },
)
def check_process(args, ctx, db):
    cfg = get_service_config({"system": args.get("system"), "service": args.get("service")}, ctx, db)
    tv = cfg.get("template_variables") or {}
    keyword = tv.get("process_keyword") or tv.get("pm2_name") or tv.get("service_name") or args.get("service")
    ssh, _ = _connect(args.get("server"))
    try:
        cmd = f"ps -ef | grep -v grep | grep -E {shlex.quote(str(keyword))} | head -20"
        code, out, err = ssh.exec(cmd, timeout=15)
        # BUG #6 修复：ps | grep | head 管道最终 exit_code 由 head 决定，
        # 即使没有匹配项也是 0。空 stdout + exit 0 必须归一为"未找到"。
        found = bool((out or "").strip())
        return {
            "server": args.get("server"),
            "keyword": keyword,
            "exit_code": 0 if found else 1,
            "found": found,
            "process_count": len([ln for ln in (out or "").splitlines() if ln.strip()]),
            "stdout": out,
            "stderr": err,
        }
    finally:
        ssh.close()


@registry.register(
    name="ops.list_service_directory",
    description="列出服务目录下文件；路径必须在服务目录下。",
    scopes=["ops:read", "server:read"],
    risk="medium",
    category="server_read",
    data_sensitivity="sensitive",
    input_schema={
        "type": "object",
        "properties": {"server": {"type": "string"}, "system": {"type": "string"}, "service": {"type": "string"}, "path": {"type": "string"}},
        "required": ["server", "system", "service"],
        "additionalProperties": False,
    },
)
def list_service_directory(args, ctx, db):
    base = _service_dir(args.get("system"), args.get("service"), ctx, db)
    path = _safe_child_path(base, args.get("path") or ".")
    ssh, _ = _connect(args.get("server"))
    try:
        code, out, err = ssh.exec(f"ls -lah {shlex.quote(path)} | sed -n '1,120p'", timeout=15)
        return {"server": args.get("server"), "path": path, "exit_code": code, "stdout": out, "stderr": err}
    finally:
        ssh.close()


@registry.register(
    name="ops.tail_service_log",
    description="查看服务日志；只允许服务目录下日志路径，最多 300 行。",
    scopes=["ops:read", "server:read"],
    risk="medium",
    category="server_read",
    data_sensitivity="sensitive",
    input_schema={
        "type": "object",
        "properties": {"server": {"type": "string"}, "system": {"type": "string"}, "service": {"type": "string"}, "log_path": {"type": "string"}, "lines": {"type": "integer"}},
        "required": ["server", "system", "service"],
        "additionalProperties": False,
    },
)
def tail_service_log(args, ctx, db):
    cfg = get_service_config({"system": args.get("system"), "service": args.get("service")}, ctx, db)
    tv = cfg.get("template_variables") or {}
    base = _service_dir(args.get("system"), args.get("service"), ctx, db)
    log_path = args.get("log_path") or tv.get("log_path") or tv.get("log_dir") or "logs"
    path = _safe_child_path(base, log_path)
    lines = min(max(int(args.get("lines") or 100), 1), _MAX_LINES)
    ssh, _ = _connect(args.get("server"))
    try:
        code, out, err = ssh.exec(f"if [ -d {shlex.quote(path)} ]; then ls -t {shlex.quote(path)}/* 2>/dev/null | head -1 | xargs -r tail -n {lines}; else tail -n {lines} {shlex.quote(path)}; fi", timeout=20)
        return {"server": args.get("server"), "path": path, "lines": lines, "exit_code": code, "stdout": out, "stderr": err}
    finally:
        ssh.close()


@registry.register(
    name="ops.run_health_check",
    description="执行服务健康检查。优先使用 health_check_command；未配置时检查进程关键字。",
    scopes=["ops:read", "server:read"],
    risk="high",
    category="server_read",
    data_sensitivity="sensitive",
    input_schema={
        "type": "object",
        "properties": {"server": {"type": "string"}, "system": {"type": "string"}, "service": {"type": "string"}},
        "required": ["server", "system", "service"],
        "additionalProperties": False,
    },
)
def run_health_check(args, ctx, db):
    cfg = get_service_config({"system": args.get("system"), "service": args.get("service")}, ctx, db)
    tv = cfg.get("template_variables") or {}
    base = _service_dir(args.get("system"), args.get("service"), ctx, db)
    command = tv.get("health_check_command") or tv.get("check_command") or ""
    if command:
        # Force command execution under the configured service directory. The
        # command itself must come from OPS service config, never raw model input.
        command = f"cd {shlex.quote(base)} && ({command})"
    else:
        keyword = tv.get("process_keyword") or tv.get("pm2_name") or tv.get("service_name") or args.get("service")
        command = f"ps -ef | grep -v grep | grep -E {shlex.quote(str(keyword))} | head -20"
    ssh, _ = _connect(args.get("server"))
    try:
        code, out, err = ssh.exec(command, timeout=30)
        return {"server": args.get("server"), "command_source": "service_config" if (tv.get("health_check_command") or tv.get("check_command")) else "process_keyword", "exit_code": code, "healthy": code == 0 and bool((out or "").strip()), "stdout": out, "stderr": err}
    finally:
        ssh.close()


def _truncation_note(returned: int, total: int) -> str:
    """limit 生效时的补充说明，避免把"返回条数"当成"总数"（AI 会据此判断规模）。"""
    if returned >= total:
        return ""
    return f"（仅返回前 {returned} 条，实际共 {total} 条；可提高 limit 或加 keyword 缩小范围）"


def _filter_items(items, keyword: str = "", limit: int = 100):
    """按关键字过滤并截断，返回 ``(当前返回列表, 过滤后的真实总数)``。

    历史缺陷：本函数只返回截断后的列表，调用方用 ``len(items)`` 充当
    ``total`` 与 summary 里的"查询到 N 台/个"，limit 生效时就会少报总数
    （与巡检风险计数口径不一致属同一类问题）。
    """
    keyword = str(keyword or "").strip().lower()
    result = []
    for item in items or []:
        if keyword:
            blob = " ".join(str(item.get(k, "")) for k in ("name", "host", "group", "system_name", "display_name", "id")).lower()
            if keyword not in blob:
                continue
        result.append(item)
    try:
        limit = max(1, min(int(limit or 100), 500))
    except Exception:
        limit = 100
    return result[:limit], len(result)


@registry.register(
    name="ops.list_servers",
    title="查询服务器资产",
    description="列出数据库中的服务器。支持按 group / env 分组筛选与 keyword 关键字过滤。group 字段可与 'ops.list_server_groups' 工具配合使用，先列出可选分组，再按 group 名称发起巡检。",
    scopes=["ops:read", "server:read"],
    risk="low",
    category="server_read",
    ai_callable=True,
    ai_auto_callable=True,
    data_sensitivity="internal",
    input_schema={
        "type": "object",
        "properties": {
            "keyword": {"type": "string"},
            "group": {"type": "string", "description": "按服务器分组精确筛选（区分大小写不敏感）。例如 'crypto'。"},
            "limit": {"type": "integer", "default": 100},
        },
        "additionalProperties": False,
    },
)
def list_servers_tool(args, ctx, db):
    from app.maintenance.server_assets import list_server_assets
    items = list_server_assets(db)
    group = str(args.get("group") or "").strip().lower()
    if group:
        items = [x for x in items if str(x.get("group") or "").strip().lower() == group]
    items, total = _filter_items(items, args.get("keyword") or "", args.get("limit") or 100)
    return {
        "items": items,
        "total": total,
        "summary": f"查询到 {total} 台服务器{_truncation_note(len(items), total)}",
    }


@registry.register(
    name="ops.list_server_groups",
    title="查询服务器分组",
    description="列出所有可用的服务器分组（group / env），以及每组的服务器总数、可巡检数、在线数。AI 巡检前应先调用本工具取得分组清单，再通过 group 名称筛选服务器或发起分组巡检。",
    scopes=["ops:read", "server:read"],
    risk="low",
    category="server_read",
    ai_callable=True,
    ai_auto_callable=True,
    data_sensitivity="internal",
    related_tools=["ops.list_servers", "ops.inspection.run_servers_batch"],
    input_schema={"type": "object", "properties": {}, "additionalProperties": False},
)
def list_server_groups_tool(args, ctx, db):
    from app.services.inspection_center import list_server_groups
    groups = list_server_groups()
    return {"items": groups, "total": len(groups), "summary": f"共 {len(groups)} 个服务器分组"}


@registry.register(
    name="ops.list_systems",
    title="查询系统/项目配置",
    description="列出配置中心中的系统/项目清单。",
    scopes=["ops:read"],
    risk="low",
    category="app",
    ai_callable=True,
    ai_auto_callable=True,
    input_schema={"type": "object", "properties": {"keyword": {"type": "string"}, "limit": {"type": "integer", "default": 100}}, "additionalProperties": False},
)
def list_systems_tool(args, ctx, db):
    systems = _inventory.list_systems() or {}
    items = []
    for name, cfg in systems.items():
        cfg = cfg or {}
        items.append({
            "name": name,
            "display_name": cfg.get("display_name") or name,
            "servers": cfg.get("servers") or [],
            "service_count": len(cfg.get("services") or []),
            "has_environments": bool(cfg.get("environments")),
        })
    items, total = _filter_items(items, args.get("keyword") or "", args.get("limit") or 100)
    return {
        "items": items,
        "total": total,
        "summary": f"查询到 {total} 个系统/项目{_truncation_note(len(items), total)}",
    }


@registry.register(
    name="ops.list_services",
    title="查询服务配置",
    description="列出数据库中的系统/项目服务配置。默认只返回摘要（不含大段 template_variables 部署配置）；需要部署路径/环境变量等完整配置时才传 detail=full。",
    scopes=["ops:read"],
    risk="low",
    category="app",
    ai_callable=True,
    ai_auto_callable=True,
    input_schema={
        "type": "object",
        "properties": {
            "system": {"type": "string"},
            "keyword": {"type": "string"},
            "limit": {"type": "integer", "default": 100},
            "detail": {
                "type": "string",
                "enum": ["summary", "full"],
                "description": "返回粒度：summary（默认）仅摘要字段；full 额外带完整 template_variables（部署路径/环境变量等，体积大，仅在确实需要时使用）",
            },
        },
        "additionalProperties": False,
    },
)
def list_services_tool(args, ctx, db):
    system = str(args.get("system") or "").strip()
    full = str(args.get("detail") or "summary").strip().lower() == "full"
    items = []
    from app.db.models import Service
    query = db.query(Service)
    if system:
        query = query.filter(Service.system_name == system)
    for row in query.order_by(Service.system_name, Service.name).all():
        item = {
            "system_name": row.system_name,
            "name": row.name,
            "display_name": row.display_name or row.name,
            "template": row.template or "",
            "servers": row.servers or [],
            "source": "database",
        }
        template_variables = row.template_variables if isinstance(row.template_variables, dict) else {}
        if full:
            item["template_variables"] = template_variables or {}
        else:
            # 默认摘要仍带按次开关名：agent 必须知道哪个服务支持哪个 env flag，
            # 这部分很小且常被需要；其余部署细节走 detail=full。
            flags = template_variables.get("env_flags")
            if isinstance(flags, dict) and flags:
                item["env_flags"] = {str(k): str(v) for k, v in flags.items()}
        items.append(item)
    items, total = _filter_items(items, args.get("keyword") or "", args.get("limit") or 100)
    summary = f"查询到 {total} 个服务{_truncation_note(len(items), total)}"
    if not full:
        summary += "（摘要模式，未含 template_variables；需要完整配置传 detail=full）"
    return {
        "items": items,
        "total": total,
        "summary": summary,
    }


@registry.register(
    name="ops.list_environments",
    title="查询环境配置",
    description=(
        "列出系统/项目发布环境，返回每个环境的服务器清单（servers）与服务级 env→servers 映射"
        "（service_server_map）。发布计划 parameters.targets 必须用这里的目标服务器名。"
    ),
    scopes=["ops:read"],
    risk="low",
    category="app",
    ai_callable=True,
    ai_auto_callable=True,
    input_schema={
        "type": "object",
        "properties": {
            "system": {"type": "string", "description": "系统名，如 crypto-trader"},
            "service": {"type": "string", "description": "可选：只看某个服务的 env→servers 映射"},
            "limit": {"type": "integer", "default": 100},
        },
        "additionalProperties": False,
    },
)
def list_environments_tool(args, ctx, db):
    system = str(args.get("system") or "").strip()
    items = []
    seen = set()
    from app.db.models import Environment, Service, SystemEnvironment
    query = db.query(SystemEnvironment)
    if system:
        query = query.filter(SystemEnvironment.system_name == system)
    for row in query.order_by(SystemEnvironment.system_name, SystemEnvironment.name).all():
        seen.add((row.system_name, row.name))
        # servers 是发布计划 parameters.targets 的唯一权威来源。此前该字段未回传，
        # 导致 AI 客户端无法判断"生产该发哪几台"，只能凭服务器名里的环境字样猜
        # （2026-09-11 审计发现）。
        raw_servers = row.servers if isinstance(row.servers, list) else json.loads(row.servers or "[]")
        server_names = [
            str(s.get("id") if isinstance(s, dict) else s)
            for s in raw_servers
            if (s.get("id") if isinstance(s, dict) else s)
        ]
        items.append({
            "system_name": row.system_name,
            "name": row.name,
            "display_name": row.display_name or row.name,
            "category": row.category,
            "servers": server_names,
            "variables": row.variables or {},
            "source": "database",
        })
    for row in db.query(Environment).order_by(Environment.name).all():
        items.append({
            "name": row.name,
            "display_name": (row.variables or {}).get("display_name") or row.name,
            "variables": row.variables or {},
            "source": "database",
        })

    # 服务级 env→servers（services.template_variables.servers_by_env）：告诉客户端
    # 每个服务在该环境实际跑在哪几台上（例如 system 只在主节点）。
    service_server_map: dict = {}
    svc_query = db.query(Service)
    if system:
        svc_query = svc_query.filter(Service.system_name == system)
    service_filter = str(args.get("service") or "").strip()
    if service_filter:
        svc_query = svc_query.filter(Service.name == service_filter)
    for svc in svc_query.order_by(Service.name).all():
        tv = svc.template_variables if isinstance(svc.template_variables, dict) else json.loads(svc.template_variables or "{}")
        env_map = (tv or {}).get("servers_by_env") or {}
        if isinstance(env_map, dict) and env_map:
            service_server_map[svc.name] = {str(k): list(v or []) for k, v in env_map.items()}

    try:
        limit = max(1, min(int(args.get("limit") or 100), 500))
    except Exception:
        limit = 100
    total = len(items)
    page = items[:limit]
    return {
        "items": page,
        "total": total,
        "service_server_map": service_server_map,
        "summary": (
            f"查询到 {total} 个环境；{len(service_server_map)} 个服务带环境服务器映射"
            f"{_truncation_note(len(page), total)}"
        ),
    }


# ─── Server CRUD ────────────────────────────────────────────────────────────


@registry.register(
    name="ops.get_server",
    description="获取单台服务器详情。Use when user asks about a specific server's configuration. 中文: 查看服务器详情/服务器配置.",
    scopes=["ops:read"],
    risk="low",
    category="server_read",
    write=False,
    ai_callable=True,
    ai_auto_callable=False,
    data_sensitivity="sensitive",
    input_schema={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "服务器名称"},
        },
        "required": ["name"],
    },
)
def get_server_tool(args, ctx, db):
    from config_manager import get_server_by_name
    name = args.get("name", "")
    srv = get_server_by_name(name)
    if not srv:
        return {"found": False, "name": name}
    return {
        "found": True,
        "name": name,
        "host": srv.get("host", ""),
        "port": srv.get("port", 22),
        "user": srv.get("user", ""),
        "jump_host": srv.get("jump_host", ""),
        "status": srv.get("status", "unknown"),
    }


# ─── System CRUD ────────────────────────────────────────────────────────────


# ─── Service CRUD ───────────────────────────────────────────────────────────


# ─── Environment CRUD ───────────────────────────────────────────────────────


# ─── Server Group Write Operations ──────────────────────────────────────────


# ─── Service Control (restart / stop / start / update) ──────────────────────

def _env_prefix(env: dict | None = None) -> str:
    """将环境变量 dict 渲染为命令前缀，如 'SYSTEM_TRACE=true OTHER=1 '。"""
    if not env:
        return ""
    return " ".join(f"{k}={shlex.quote(str(v))}" for k, v in env.items()) + " "


def _has_top_level_chain(cmd: str) -> bool:
    """检测命令串在引号外是否存在 shell 链接符（&& / || / ; / | / &）。

    用于 env 前缀渲染形式的选择：复合命令的变量必须用 export 前缀才能
    覆盖后续段；简单命令用内联 K=V 前缀即可。引号内的操作符不计数。
    """
    quote = ""
    i = 0
    n = len(cmd)
    while i < n:
        c = cmd[i]
        if quote:
            if c == quote:
                quote = ""
        elif c in ("'", '"'):
            quote = c
        elif c in ("&", "|", ";"):
            return True
        i += 1
    return False


def _env_tool_schema(example: str) -> dict:
    """MCP 工具 input_schema 的 env 参数定义（容器创建期变量，如 trace 开关）。"""
    return {
        "type": "object",
        "description": (
            "环境变量前缀（可选，dict[str,str]），渲染到整条命令前，作用于 pull/up 等"
            "子命令——变量在容器创建期生效（compose 插值/容器环境）。"
            f"示例：{{{example}}}；不传即保持默认（不设置该变量）。"
        ),
        "additionalProperties": {"type": "string"},
    }


def _compose_args_tool_schema() -> dict:
    """MCP 工具 input_schema 的 compose_args 参数定义（追加到 up/restart 子命令）。"""
    return {
        "type": "array",
        "items": {"type": "string"},
        "description": "追加到 docker compose up/restart 子命令的参数（可选，如 --force-recreate）。",
    }


def _parse_env_tool_args(args: dict) -> tuple[dict | None, list[str] | None]:
    """从工具入参解析 env/compose_args，轻校验后透传给命令生成器。

    env 值统一转字符串；非法类型直接报 ValueError（由工具层返回 4xx/错误结果）。
    """
    env_raw = args.get("env")
    env: dict | None = None
    if env_raw is not None:
        if not isinstance(env_raw, dict):
            raise ValueError('env 必须是对象（dict[str,str]），如 {"SYSTEM_TRACE": "true"}')
        env = {str(k): str(v) for k, v in env_raw.items()} or None
    args_raw = args.get("compose_args")
    compose_args: list[str] | None = None
    if args_raw is not None:
        if not isinstance(args_raw, list) or not all(isinstance(x, str) for x in args_raw):
            raise ValueError('compose_args 必须是字符串数组，如 ["--force-recreate"]')
        compose_args = [str(x) for x in args_raw] or None
    return env, compose_args


_ALL_COMPOSE_SERVICES = "*"


def _resolve_compose_service_name(cfg: dict, compose_service: str = "") -> str:
    """解析 docker compose 的目标服务名（含服务名兜底）。

    顺序：显式参数 → template_variables.compose_service → OPS 服务名兜底。
    返回空串表示"作用于整个 compose 项目"，且只有显式写 `compose_service: "*"`
    才会得到空串：2026-09-21 之前"配置里没写"同样得到空串，于是
    `docker compose pull` / `up -d` 会静默作用于整个项目，把"更新某一个服务"
    放大成"拉取并重建整套 compose"，失败面扩散到与本次变更无关的服务。
    兜底名不是 compose 服务时 docker 会显式报 no such service（响亮失败优于静默放大）。
    """
    tv = cfg.get("template_variables") or {}
    if compose_service:
        return "" if compose_service == _ALL_COMPOSE_SERVICES else str(compose_service)
    explicit = tv.get("compose_service")
    if explicit:
        return "" if explicit == _ALL_COMPOSE_SERVICES else str(explicit)
    return str(cfg.get("name") or cfg.get("service") or tv.get("service_name") or "")


def _resolve_service_control_command(
    cfg: dict,
    action: str,
    compose_service: str = "",
    env: dict | None = None,
    compose_args: list[str] | None = None,
) -> str:
    """根据服务配置解析控制命令。

    优先级：
    1. 配置中显式指定的 restart_command / stop_command / start_command / update_command
    2. Docker Compose 服务：
       - restart: docker compose -f <file> restart [service]
       - stop:    docker compose -f <file> stop [service]
       - start:   docker compose -f <file> up -d [service] [compose_args]
       - update:  docker compose -f <file> pull [service] && docker compose -f <file> up -d --no-deps [service] [compose_args]
    3. PM2 服务：pm2 restart/stop/start/reload <pm2_name>
    4. process_keyword：pkill / 启动命令（不支持 update）

    补充分支：`generic_backend_direct` 且 `update_script` 非空时，update 走
    「cd <service_dir> && <update_script>」（与部署链路 scripted_service_update 同口径）。
    这类服务同时带 compose_dir（docker 自检用），旧逻辑会误判成 compose 服务，
    而 compose 服务名缺省为空串时 docker compose 作用于整个项目（2026-09-21 前）。
    服务名解析见 `_resolve_compose_service_name`：参数 → tv → OPS 服务名兜底，
    只有显式写 compose_service 为星号才表示整项目。

    `env`（dict[str,str]）渲染为整条命令的环境变量前缀（如 SYSTEM_TRACE=true），
    作用于该 shell 内所有的 docker compose 子命令；`compose_args`（list[str]）
    透传到 `up` / `restart` 子命令（如 --force-recreate）。两者都只影响命令
    生成，不允许直接注入任意命令行。
    """
    tv = cfg.get("template_variables") or {}
    cmd_key = f"{action}_command"
    explicit = tv.get(cmd_key)
    if explicit:
        body = str(explicit)
        if not env:
            return body
        if _has_top_level_chain(body):
            # 复合命令（pull && up 等）：内联前缀只作用于第一段，
            # 改用 export——同一 shell 内对后续所有段生效（含 up 容器创建段）
            exports = " ".join(f"export {k}={shlex.quote(str(v))};" for k, v in env.items())
            return f"{exports} {body}"
        return _env_prefix(env) + body

    template = cfg.get("template") or ""
    compose_dir = tv.get("compose_dir") or tv.get("deploy_path") or tv.get("service_dir") or ""

    # compose_service：参数 → template_variables → OPS 服务名兜底（见 _resolve_compose_service_name）
    svc_target = _resolve_compose_service_name(cfg, compose_service)
    svc_arg = shlex.quote(svc_target) if svc_target else ""

    extra = (" " + " ".join(compose_args)) if compose_args else ""

    if template == "generic_frontend":
        if action == "update":
            deploy_path = tv.get("deploy_path") or tv.get("service_dir") or "."
            update_script = tv.get("update_script") or "./www.sh"
            script_prefix = _env_prefix(env)
            return f"cd {shlex.quote(str(deploy_path))} && {script_prefix}{update_script}".strip()

    # generic_backend_direct（量化后台 updatebin 发布）：update 用服务配置的脚本并
    # cd 到 service_dir——与部署链路 scripted_service_update 同口径。必须放在下面的
    # compose 分支之前：这些服务同样带 compose_dir（docker 自检用），否则会被当成
    # Docker Compose 服务，跑无服务名的 `docker compose pull`（= 整个项目）。
    if template == "generic_backend_direct":
        update_script = str(tv.get("update_script") or "")
        # 与部署链路同口径：配置里写了 update_script（脚本或 `pm2 restart x` 这类
        # 完整命令）就执行它，不再回落到 docker compose。
        if action == "update" and update_script:
            script_dir = tv.get("service_dir") or tv.get("deploy_path") or ""
            script = f"{_env_prefix(env)}{update_script}"
            if script_dir:
                return f"cd {shlex.quote(str(script_dir))} && {script}".strip()
            return script.strip()

    if template in ("docker_compose", "crypto_docker_compose") or compose_dir:
        compose_file = tv.get("compose_file", "docker-compose.yml")
        # --env-file：compose 项目变量独立于默认 .env 时（如 env.puller），
        # 所有子命令必须带 --env-file，否则 up/pull 读错环境变量
        env_file = tv.get("env_file", "")
        ef_arg = f"--env-file {shlex.quote(env_file)} " if env_file else ""
        prefix = _env_prefix(env)
        if action == "restart":
            return f"{prefix}docker compose {ef_arg}-f {shlex.quote(compose_file)} restart {svc_arg}{extra}".strip()
        elif action == "stop":
            return f"{prefix}docker compose {ef_arg}-f {shlex.quote(compose_file)} stop {svc_arg}".strip()
        elif action == "start":
            return f"{prefix}docker compose {ef_arg}-f {shlex.quote(compose_file)} up -d {svc_arg}{extra}".strip()
        elif action == "update":
            # 拉取最新镜像并重建容器（--no-deps 避免影响依赖服务）
            pull = f"{prefix}docker compose {ef_arg}-f {shlex.quote(compose_file)} pull {svc_arg}".strip()
            up = f"{prefix}docker compose {ef_arg}-f {shlex.quote(compose_file)} up -d --no-deps {svc_arg}{extra}".strip()
            return pull + " && " + up

    pm2_name = tv.get("pm2_name") or ""
    if pm2_name:
        if action == "restart":
            return f"pm2 restart {shlex.quote(pm2_name)}"
        elif action == "stop":
            return f"pm2 stop {shlex.quote(pm2_name)}"
        elif action == "start":
            return f"pm2 start {shlex.quote(pm2_name)}"
        elif action == "update":
            # PM2 的 reload 实现零停机更新（需配合 cluster mode）
            return f"pm2 reload {shlex.quote(pm2_name)}"

    keyword = tv.get("process_keyword") or tv.get("service_name") or ""
    if keyword:
        if action == "restart":
            return f"pkill -f {shlex.quote(keyword)} && sleep 2 && cd {shlex.quote(compose_dir or '.')} && nohup {shlex.quote(keyword)} > /dev/null 2>&1 &"
        elif action == "stop":
            return f"pkill -f {shlex.quote(keyword)}"
        elif action == "start":
            return f"cd {shlex.quote(compose_dir or '.')} && nohup {shlex.quote(keyword)} > /dev/null 2>&1 &"
        elif action == "update":
            # process_keyword 部署方式不支持镜像更新，退化为 restart
            return f"pkill -f {shlex.quote(keyword)} && sleep 2 && cd {shlex.quote(compose_dir or '.')} && nohup {shlex.quote(keyword)} > /dev/null 2>&1 &"

    raise HTTPException(status_code=400, detail=f"无法确定 {action} 命令：请配置 {action}_command 或 compose_dir/pm2_name/process_keyword")


def _check_remote_dir_exists(ssh, base_dir: str) -> tuple:
    """执行控制命令前校验目标目录存在于远端服务器。

    与 full_cmd 拼装条件保持一致：base_dir 为空时跳过校验。
    返回 (ok, error_msg)；ok=False 时 error_msg 含路径上下文，供调用方决定抛异常或返回错误。
    """
    if not base_dir:
        return True, ""
    try:
        code, _, _ = ssh.exec(f"test -d {shlex.quote(base_dir)}", timeout=10)
    except Exception as exc:
        return False, f"校验 compose_dir 失败: {base_dir} ({exc})"
    if code != 0:
        return False, f"目标服务器上 compose_dir 不存在: {base_dir}"
    return True, ""


def _check_docker_status(ssh, base_dir: str, compose_file: str, compose_svc: str, env_file: str = "") -> dict:
    """通过 docker compose ps 检查容器状态，检测重启循环、架构错误等异常。

    返回 {'restart_loop': bool, 'status': str, 'containers': [...], 'restart_count': int}
    """
    result = {"restart_loop": False, "status": "unknown", "containers": [], "restart_count": 0}
    if not base_dir:
        return result

    try:
        svc_filter = f" {shlex.quote(compose_svc)}" if compose_svc else ""
        ef_arg = f"--env-file {shlex.quote(env_file)} " if env_file else ""
        ps_cmd = f"cd {shlex.quote(base_dir)} && docker compose {ef_arg}-f {shlex.quote(compose_file)} ps{svc_filter} 2>&1"
        code, out, err = ssh.exec(ps_cmd, timeout=15)
        if code != 0:
            result["status"] = f"ps_failed: {err[:200]}"
            return result

        result["ps_raw"] = out[:2000]
        lines = out.strip().split("\n")

        # 解析 docker compose ps 输出，检测状态关键字
        restarting_count = 0
        unhealthy_count = 0
        exited_count = 0
        running_count = 0
        for line in lines:
            lower = line.lower()
            if "restarting" in lower:
                restarting_count += 1
                result["containers"].append({"line": line.strip(), "status": "restarting"})
            elif "unhealthy" in lower:
                unhealthy_count += 1
                result["containers"].append({"line": line.strip(), "status": "unhealthy"})
            elif "exited" in lower or "dead" in lower:
                exited_count += 1
                result["containers"].append({"line": line.strip(), "status": "exited"})
            elif "up " in lower or "running" in lower:
                running_count += 1

        result["restart_count"] = restarting_count
        result["unhealthy_count"] = unhealthy_count
        result["exited_count"] = exited_count
        result["running_count"] = running_count

        if restarting_count > 0:
            result["restart_loop"] = True
            result["status"] = "RESTARTING"
        elif unhealthy_count > 0:
            result["status"] = "UNHEALTHY"
        elif exited_count > 0 and running_count == 0:
            result["status"] = "EXITED"
        elif running_count > 0:
            result["status"] = "RUNNING"
        else:
            result["status"] = "NO_CONTAINERS"

    except Exception as e:
        result["status"] = f"check_error: {e}"
    return result


def _get_container_logs(ssh, base_dir: str, compose_file: str, compose_svc: str, env_file: str = "") -> str:
    """获取容器最近日志，用于诊断重启原因。"""
    if not base_dir:
        return ""
    try:
        svc_filter = f" {shlex.quote(compose_svc)}" if compose_svc else ""
        ef_arg = f"--env-file {shlex.quote(env_file)} " if env_file else ""
        logs_cmd = f"cd {shlex.quote(base_dir)} && docker compose {ef_arg}-f {shlex.quote(compose_file)} logs --tail 30{svc_filter} 2>&1"
        code, out, err = ssh.exec(logs_cmd, timeout=15)
        if code != 0 and err:
            return f"logs_failed: {err[:200]}"
        return out[:3000] if out else (err[:2000] if err else "")
    except Exception as e:
        return f"logs_error: {e}"


def _execute_service_control(server_key: str, system: str, service: str, action: str, ctx, db, compose_service: str = "", env: dict | None = None, compose_args: list[str] | None = None) -> dict:
    """在指定服务器上执行服务控制操作（restart/stop/start/update）。

    返回执行结果，包含前后健康检查对比。
    Docker Compose 部署会在操作后通过 docker compose ps 验证容器状态，
    检测重启循环、架构不匹配等异常，并自动获取容器日志。
    env / compose_args 可选传递给命令生成器（trace 启动等）。
    """
    cfg = get_service_config({"system": system, "service": service}, ctx, db)
    if not cfg.get("found"):
        raise HTTPException(status_code=404, detail=f"服务配置未找到: {system}/{service}")

    command = _resolve_service_control_command(cfg, action, compose_service=compose_service, env=env, compose_args=compose_args)
    tv = cfg.get("template_variables") or {}
    base_dir = tv.get("compose_dir") or tv.get("deploy_path") or tv.get("service_dir") or ""
    template = cfg.get("template") or ""
    is_docker = template in ("docker_compose", "crypto_docker_compose") or bool(tv.get("compose_dir"))
    compose_file = tv.get("compose_file", "docker-compose.yml")
    # 与命令生成同口径：服务名兜底，保证自检范围与实际操作范围一致
    compose_svc = _resolve_compose_service_name(cfg, compose_service)

    ssh, srv = _connect(server_key)
    try:
        # 执行前健康检查
        pre_health = {}
        try:
            hc = run_health_check({"server": server_key, "system": system, "service": service}, ctx, db)
            pre_health = {"healthy": hc.get("healthy"), "stdout": hc.get("stdout", ""), "exit_code": hc.get("exit_code")}
        except Exception:
            pre_health = {"note": "pre-check skipped"}

        # 部署前路径校验：compose_dir 不存在时提前失败，避免 cd 脏错误混入 stdout
        ok, err_msg = _check_remote_dir_exists(ssh, base_dir)
        if not ok:
            raise HTTPException(status_code=400, detail=f"[{server_key}] {err_msg}")

        # 执行控制命令（update 操作需要更长超时，因为要拉取镜像）
        full_cmd = f"cd {shlex.quote(base_dir)} && {command}" if base_dir else command
        timeout = 300 if action == "update" else 120
        code, out, err = ssh.exec(full_cmd, timeout=timeout)

        # 执行后健康检查（重启/启动/更新后等待服务稳定）
        import time
        post_health = {}
        container_status = None
        if action in ("restart", "start", "update"):
            # 等待更长时间让服务稳定：update 需要拉镜像和重建容器，耗时更长
            wait_sec = 15 if action == "update" else 8
            time.sleep(wait_sec)

            # Docker Compose 部署：通过 docker compose ps 验证容器状态，
            # 检测重启循环、架构错误、OOM 等问题
            if is_docker:
                env_file = tv.get("env_file", "")
                container_status = _check_docker_status(ssh, base_dir, compose_file, compose_svc, env_file)

            # 检测到重启循环时，自动获取容器日志辅助诊断
            if container_status and container_status.get("restart_loop"):
                container_status["logs_tail"] = _get_container_logs(
                    ssh, base_dir, compose_file, compose_svc, tv.get("env_file", "")
                )

            try:
                hc = run_health_check({"server": server_key, "system": system, "service": service}, ctx, db)
                post_health = {"healthy": hc.get("healthy"), "stdout": hc.get("stdout", ""), "exit_code": hc.get("exit_code")}
            except Exception:
                post_health = {"note": "post-check skipped"}

        return {
            "server": server_key,
            "system": system,
            "service": service,
            "action": action,
            "command": full_cmd,
            "exit_code": code,
            "stdout": out,
            "stderr": err,
            "pre_health": pre_health,
            "post_health": post_health,
            "container_status": container_status,
            "success": code == 0 and (not container_status or not container_status.get("restart_loop")),
        }
    finally:
        ssh.close()


@registry.register(
    name="ops.restart_service",
    title="重启服务",
    description="在指定服务器上重启服务。支持 Docker Compose / PM2 / process_keyword。高危操作，需要人工审批。中文: 重启服务/重启应用.",
    scopes=["ops:read", "server:read"],
    risk="high",
    category="server_write",
    write=True,
    requires_confirmation=True,
    requires_human_approval=True,
    data_sensitivity="sensitive",
    input_schema={
        "type": "object",
        "properties": {
            "server": {"type": "string", "description": "服务器名称"},
            "system": {"type": "string", "description": "系统名称"},
            "service": {"type": "string", "description": "服务名称"},
            "confirm_text": {"type": "string", "description": "确认短语: RESTART <server>/<service>"},
        },
        "required": ["server", "system", "service", "confirm_text"],
        "additionalProperties": False,
    },
)
def restart_service(args, ctx, db):
    server = args.get("server", "")
    system = args.get("system", "")
    service = args.get("service", "")
    confirm = args.get("confirm_text", "")
    expected = f"RESTART {server}/{service}"
    if confirm != expected:
        return {"ok": False, "error": f"confirm_text must be '{expected}'"}
    result = _execute_service_control(server, system, service, "restart", ctx, db)
    result["ok"] = result.get("success", False)
    return result


@registry.register(
    name="ops.stop_service",
    title="停止服务",
    description="在指定服务器上停止服务。支持 Docker Compose / PM2 / process_keyword。高危操作，需要人工审批。中文: 停止服务/关闭应用.",
    scopes=["ops:read", "server:read"],
    risk="high",
    category="server_write",
    write=True,
    requires_confirmation=True,
    requires_human_approval=True,
    data_sensitivity="sensitive",
    input_schema={
        "type": "object",
        "properties": {
            "server": {"type": "string", "description": "服务器名称"},
            "system": {"type": "string", "description": "系统名称"},
            "service": {"type": "string", "description": "服务名称"},
            "confirm_text": {"type": "string", "description": "确认短语: STOP <server>/<service>"},
        },
        "required": ["server", "system", "service", "confirm_text"],
        "additionalProperties": False,
    },
)
def stop_service(args, ctx, db):
    server = args.get("server", "")
    system = args.get("system", "")
    service = args.get("service", "")
    confirm = args.get("confirm_text", "")
    expected = f"STOP {server}/{service}"
    if confirm != expected:
        return {"ok": False, "error": f"confirm_text must be '{expected}'"}
    result = _execute_service_control(server, system, service, "stop", ctx, db)
    result["ok"] = result.get("success", False)
    return result


@registry.register(
    name="ops.start_service",
    title="启动服务",
    description="在指定服务器上启动服务。支持 Docker Compose / PM2 / process_keyword。可选 env（dict）按次设置容器创建期变量（如 SYSTEM_TRACE=true）；compose_args 追加 up 参数。高危操作，需要人工审批。中文: 启动服务/开启应用/按次设置trace变量.",
    scopes=["ops:read", "server:read"],
    risk="high",
    category="server_write",
    write=True,
    requires_confirmation=True,
    requires_human_approval=True,
    data_sensitivity="sensitive",
    input_schema={
        "type": "object",
        "properties": {
            "server": {"type": "string", "description": "服务器名称"},
            "system": {"type": "string", "description": "系统名称"},
            "service": {"type": "string", "description": "服务名称"},
            "env": _env_tool_schema("SYSTEM_TRACE=true 触发链路 trace 等容器创建期变量"),
            "compose_args": _compose_args_tool_schema(),
            "confirm_text": {"type": "string", "description": "确认短语: START <server>/<service>"},
        },
        "required": ["server", "system", "service", "confirm_text"],
        "additionalProperties": False,
    },
)
def start_service(args, ctx, db):
    server = args.get("server", "")
    system = args.get("system", "")
    service = args.get("service", "")
    confirm = args.get("confirm_text", "")
    env, compose_args = _parse_env_tool_args(args)
    expected = f"START {server}/{service}"
    if confirm != expected:
        return {"ok": False, "error": f"confirm_text must be '{expected}'"}
    result = _execute_service_control(
        server, system, service, "start", ctx, db, env=env, compose_args=compose_args,
    )
    result["ok"] = result.get("success", False)
    return result


@registry.register(
    name="ops.update_service_runtime",
    title="拉取镜像并重新部署容器（docker pull + docker compose up）",
    description=(
        "拉取最新 Docker 镜像并重新部署容器：执行 docker pull + docker compose up -d 重建服务容器。"
        "用于更新服务到新版本、滚动更新、容器重启部署。"
        "Docker Compose: docker compose pull [service] && docker compose up -d --no-deps [service]；"
        "PM2: pm2 reload <name>。"
        "可选 env（dict）按次设置容器创建期变量（如 {\"TRANSACTION_TRACE\": \"true\"}，"
        "复合命令用 export 前缀覆盖整条 pull+up 链）；compose_args 追加 up 参数。"
        "高危操作，需要人工审批。"
        "keywords: docker pull, 拉镜像, 重新部署, 重新部署容器, 重启容器, 滚动更新, container restart, redeploy, update image, trace."
    ),
    scopes=["ops:read", "server:read"],
    risk="high",
    category="server_write",
    write=True,
    requires_confirmation=True,
    requires_human_approval=True,
    data_sensitivity="sensitive",
    keywords=[
        "docker pull", "拉镜像", "拉取镜像", "重新部署", "重新部署容器",
        "重启容器", "滚动更新", "container restart", "redeploy", "update image",
        "docker compose up", "重建容器", "更新服务",
    ],
    aliases=["docker_pull", "redeploy_container", "pull_and_restart"],
    input_schema={
        "type": "object",
        "properties": {
            "server": {"type": "string", "description": "服务器名称"},
            "system": {"type": "string", "description": "系统名称"},
            "service": {"type": "string", "description": "服务名称"},
            "compose_service": {
                "type": "string",
                "description": (
                    "Docker Compose 服务名（可选）。指定时只拉取并更新该服务；未指定时用 OPS 服务名兜底；"
                    "显式写 '*' 才表示作用于整个 compose 项目（不再默认全项目）。"
                ),
            },
            "env": _env_tool_schema("TRANSACTION_TRACE=true 触发因子/链路 trace 等容器创建期变量"),
            "compose_args": _compose_args_tool_schema(),
            "confirm_text": {"type": "string", "description": "确认短语: UPDATE <server>/<service>"},
        },
        "required": ["server", "system", "service", "confirm_text"],
        "additionalProperties": False,
    },
)
def update_service_runtime(args, ctx, db):
    server = args.get("server", "")
    system = args.get("system", "")
    service = args.get("service", "")
    confirm = args.get("confirm_text", "")
    compose_service = args.get("compose_service", "")
    env, compose_args = _parse_env_tool_args(args)
    expected = f"UPDATE {server}/{service}"
    if confirm != expected:
        return {"ok": False, "error": f"confirm_text must be '{expected}'"}
    result = _execute_service_control(
        server, system, service, "update", ctx, db,
        compose_service=compose_service, env=env, compose_args=compose_args,
    )
    result["ok"] = result.get("success", False)
    return result
