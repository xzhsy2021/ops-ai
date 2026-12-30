from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List

from fastapi import HTTPException
from app.services.tool_registry import registry


def _actor(ctx) -> str:
    return getattr(ctx, "username", "") or getattr(ctx, "token_owner", "") or "mcp-ai"


def _inspection_followup(result: Dict[str, Any]) -> Dict[str, Any]:
    payload = dict(result or {})
    run = payload.get("run") if isinstance(payload.get("run"), dict) else {}
    runs = payload.get("runs") if isinstance(payload.get("runs"), list) else []
    run_ids = [str(item.get("id")) for item in runs if isinstance(item, dict) and item.get("id")]
    if run.get("id"):
        payload["run_id"] = str(run.get("id"))
        run_ids = [payload["run_id"]]
    if run_ids:
        payload["run_ids"] = run_ids
        payload.setdefault("status", str(run.get("status") or ("PARTIAL" if payload.get("failed") else "COMPLETED")))
        # 第 13 轮：这里此前建议调用两个早已随 MCP 工具面收窄而移除的工具
        # （巡检运行详情 / 巡检摘要，均无任何注册定义）→ AI 按建议调用必然失败。
        # 现在只给出真实存在的后续工具。
        payload["next_actions"] = [
            {"tool": "ops.inspection.get_run_raw_output", "arguments": {"run_id": run_ids[0]}, "description": "Fetch the run detail with raw command output and evidence."},
            {"tool": "ops.inspection.generate_report", "arguments": {"run_id": run_ids[0]}, "description": "Generate an inspection report artifact for this run."},
        ]
    return payload


def _strings(value: Any) -> List[str]:
    if value is None:
        return []
    raw = value if isinstance(value, list) else [value]
    result: List[str] = []
    seen = set()
    for item in raw:
        text = str(item or "").strip()
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result


def _batch_groups(args: Dict[str, Any]) -> List[str]:
    groups = _strings(args.get("groups"))
    if args.get("group") and not groups:
        groups = _strings([args.get("group")])
    return groups


def _batch_categories(args: Dict[str, Any]) -> List[str]:
    return _strings(args.get("categories"))


def _batch_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except Exception:
        number = default
    return max(low, min(number, high))


def _batch_preview(args: Dict[str, Any]) -> Dict[str, Any]:
    from app.services import inspection_center as svc

    server_ids = _strings(args.get("server_ids"))
    groups = _batch_groups(args)
    all_servers = bool(args.get("all_servers", False))
    if not (server_ids or groups or all_servers):
        raise HTTPException(status_code=400, detail="server_ids / groups / all_servers 至少提供一个")

    skip_disabled = bool(args.get("skip_disabled", True))
    resolved = svc.resolve_servers_for_inspection(
        server_ids,
        all_servers=all_servers,
        skip_disabled=skip_disabled,
        groups=groups or None,
    )
    categories = _batch_categories(args)
    concurrency = _batch_int(args.get("concurrency"), svc.DEFAULT_BATCH_CONCURRENCY, 1, svc.MAX_BATCH_CONCURRENCY)
    batch_size = _batch_int(args.get("batch_size"), svc.DEFAULT_BATCH_SIZE, 1, svc.MAX_BATCH_SIZE)
    command_timeout_seconds = _batch_int(args.get("command_timeout_seconds"), svc.DEFAULT_COMMAND_TIMEOUT_SECONDS, 5, svc.MAX_COMMAND_TIMEOUT_SECONDS)
    run_timeout_seconds = _batch_int(args.get("run_timeout_seconds"), svc.DEFAULT_RUN_TIMEOUT_SECONDS, 30, svc.MAX_RUN_TIMEOUT_SECONDS)
    eligible_ids = _strings(resolved.get("eligible_ids") or [])
    payload = {
        "server_ids": eligible_ids,
        "groups": groups,
        "all_servers": all_servers,
        "categories": categories,
        "concurrency": concurrency,
        "batch_size": batch_size,
        "command_timeout_seconds": command_timeout_seconds,
        "run_timeout_seconds": run_timeout_seconds,
        "skip_disabled": skip_disabled,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    fingerprint = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    confirm_text = f"确认巡检 {fingerprint}"
    legacy_text = "CONFIRM ops.inspection.run_servers_batch"
    batch_count = (len(eligible_ids) + batch_size - 1) // batch_size if eligible_ids else 0
    return {
        "status": "confirmation_required",
        "summary": f"将巡检 {len(eligible_ids)} 台服务器，跳过 {resolved.get('skipped_count', 0)} 台；并发 {concurrency}，每批 {batch_size} 台。",
        "eligible": resolved.get("eligible") or [],
        "eligible_ids": eligible_ids,
        "eligible_count": len(eligible_ids),
        "skipped": resolved.get("skipped") or [],
        "skipped_count": int(resolved.get("skipped_count") or 0),
        "total_requested": int(resolved.get("total_requested") or 0),
        "categories": categories,
        "groups": groups,
        "all_servers": all_servers,
        "skip_disabled": skip_disabled,
        "execution_plan": {
            "concurrency": concurrency,
            "batch_size": batch_size,
            "batch_count": batch_count,
            "command_timeout_seconds": command_timeout_seconds,
            "run_timeout_seconds": run_timeout_seconds,
        },
        "confirmation": {
            "confirm_text": confirm_text,
            "expected_confirm_text": confirm_text,
            "legacy_confirm_text": legacy_text,
            "accepted_confirm_texts": [confirm_text, legacy_text],
            "fingerprint": fingerprint,
            "target_count": len(eligible_ids),
            "mode": "one-click-friendly",
            "description": "请确认本次巡检目标、巡检项、并发和超时设置。确认短语为短中文格式，已绑定目标和参数；目标变化后请重新预览。",
        },
    }


def _validate_batch_confirmation(args: Dict[str, Any]) -> Dict[str, Any]:
    preview = _batch_preview(args)
    confirmation = preview.get("confirmation") or {}
    expected = str(confirmation.get("confirm_text") or "").strip()
    supplied = str(args.get("confirm_text") or "").strip()
    if supplied != expected:
        raise HTTPException(
            status_code=428,
            detail={
                "code": "CONFIRMATION_REQUIRED",
                "message": "批量巡检需要先预览并使用当前中文确认短语",
                "expected_confirm_text": expected,
                "accepted_confirm_texts": [expected],
                "confirmation": confirmation,
                "preview": {
                    "eligible_count": preview.get("eligible_count"),
                    "skipped_count": preview.get("skipped_count"),
                    "categories": preview.get("categories"),
                    "groups": preview.get("groups"),
                },
            },
        )
    return preview


@registry.register(
    name="ops.inspection.list_runs",
    title="查询巡检记录",
    description="查询服务器/项目巡检执行记录，供 AI 分析最近巡检状态。",
    scopes=["ops:read"],
    risk="low",
    category="inspection",
    write=False,
    ai_callable=True,
    ai_auto_callable=True,
    data_sensitivity="internal",
    output_masking=True,
    recommended_use_cases=["巡检摘要", "项目健康分析", "风险分析"],
    example_prompts=["项目 A 最近一次巡检有什么问题？", "列出最近 10 条巡检记录"],
    related_tools=["ops.inspection.get_run_raw_output", "ops.inspection.generate_report"],
    input_schema={
        "type": "object",
        "properties": {
            "scope_type": {"type": "string"},
            "project_id": {"type": "string"},
            "server_id": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100},
        },
        "additionalProperties": False,
    },
)
def list_runs(args: Dict[str, Any], ctx, db):
    from app.services.inspection_center import list_runs as svc_list_runs
    return svc_list_runs(
        db,
        scope_type=args.get("scope_type") or "",
        server_id=args.get("server_id") or "",
        project_id=args.get("project_id") or "",
        limit=args.get("limit") or 20,
    )


@registry.register(
    name="ops.inspection.generate_report",
    title="生成巡检报告",
    description="基于指定巡检记录生成报告中心制品。",
    scopes=["ops:read", "audit:read"],
    risk="low",
    category="inspection",
    write=False,
    ai_callable=True,
    ai_auto_callable=False,
    data_sensitivity="internal",
    output_masking=True,
    input_schema={
        "type": "object",
        "properties": {"run_id": {"type": "string"}, "format": {"type": "string", "enum": ["json", "md"]}, "title": {"type": "string"}},
        "required": ["run_id"],
        "additionalProperties": False,
    },
)
def generate_report(args: Dict[str, Any], ctx, db):
    from app.services.report_center import generate_report as svc_generate_report
    return svc_generate_report(db, report_type="inspection", target_id=args.get("run_id") or "", fmt=args.get("format") or "md", created_by=_actor(ctx), title=args.get("title") or "")


@registry.register(
    name="ops.inspection.run_server",
    title="执行服务器巡检",
    description="发起服务器巡检。该操作会连接服务器执行只读巡检命令，AI/MCP token 不允许自动执行。",
    scopes=["ops:read", "ops:write"],
    risk="high",
    category="inspection_execute",
    write=True,
    requires_confirmation=True,
    requires_human_approval=True,
    ai_callable=True,
    ai_auto_callable=False,
    data_sensitivity="sensitive",
    output_masking=True,
    input_schema={"type": "object", "properties": {"server_id": {"type": "string"}, "categories": {"type": "array", "items": {"type": "string"}}, "confirm_text": {"type": "string", "description": "用户确认短语（与高风险工具 expected_confirm_text 匹配）"}, "environment": {"type": "string"}}, "required": ["server_id"], "additionalProperties": False},
)
def run_server(args: Dict[str, Any], ctx, db):
    from app.services.inspection_center import run_server_inspection as svc_run_server
    return _inspection_followup(svc_run_server(db, server_id=args.get("server_id") or "", categories=args.get("categories") or [], created_by=_actor(ctx)))


@registry.register(
    name="ops.inspection.profile.list",
    title="查询巡检方案",
    description="查询可复用的服务器巡检方案，供 MCP/AI 选择日巡、周巡、月巡或分组巡检流程。",
    scopes=["ops:read"],
    risk="low",
    category="inspection",
    write=False,
    ai_callable=True,
    ai_auto_callable=True,
    data_sensitivity="internal",
    output_masking=True,
    related_tools=["ops.inspection.profile.preview", "ops.inspection.profile.run"],
    input_schema={
        "type": "object",
        "properties": {"include_disabled": {"type": "boolean"}},
        "additionalProperties": False,
    },
)
def profile_list(args: Dict[str, Any], ctx, db):
    from app.services.inspection_profiles import list_profiles

    return list_profiles(db, include_disabled=bool(args.get("include_disabled", False)))


@registry.register(
    name="ops.inspection.profile.preview",
    title="预览巡检方案目标",
    description="解析巡检方案的实际目标服务器、巡检项和确认短语。执行前应先调用本工具。",
    scopes=["ops:read"],
    risk="low",
    category="inspection",
    write=False,
    ai_callable=True,
    ai_auto_callable=True,
    data_sensitivity="internal",
    output_masking=True,
    related_tools=["ops.inspection.profile.run", "ops.list_server_groups", "ops.list_servers"],
    input_schema={
        "type": "object",
        "properties": {"profile_id": {"type": "string"}},
        "required": ["profile_id"],
        "additionalProperties": False,
    },
)
def profile_preview(args: Dict[str, Any], ctx, db):
    from app.services.inspection_profiles import preview_profile

    return preview_profile(db, args.get("profile_id") or "")


@registry.register(
    name="ops.inspection.profile.run",
    title="执行巡检方案",
    description="按已保存巡检方案执行批量服务器巡检。需要使用 profile.preview 返回的 RUN INSPECTION 短语确认。",
    scopes=["ops:read", "ops:write"],
    risk="high",
    category="inspection_execute",
    write=True,
    requires_confirmation=True,
    requires_human_approval=True,
    ai_callable=True,
    ai_auto_callable=False,
    data_sensitivity="sensitive",
    output_masking=True,
    related_tools=["ops.inspection.profile.preview", "ops.inspection.get_run_raw_output", "ops.inspection.generate_report"],
    input_schema={
        "type": "object",
        "properties": {
            "profile_id": {"type": "string"},
            "expected_count": {"type": "integer", "minimum": 0},
            "fingerprint": {"type": "string"},
            "confirm_text": {"type": "string", "description": "profile.preview 返回的 RUN INSPECTION 确认短语"},
        },
        "required": ["profile_id"],
        "additionalProperties": False,
    },
)
def profile_run(args: Dict[str, Any], ctx, db):
    from app.services.inspection_profiles import preview_profile, run_profile

    profile_id = args.get("profile_id") or ""
    if not args.get("confirm_text"):
        preview = preview_profile(db, profile_id)
        return {
            **preview,
            "status": "confirmation_required",
            "next_actions": [
                {
                    "tool": "ops.inspection.profile.run",
                    "arguments": {
                        "profile_id": profile_id,
                        "expected_count": preview.get("eligible_count") or 0,
                        "fingerprint": (preview.get("confirmation") or {}).get("fingerprint"),
                        "confirm_text": (preview.get("confirmation") or {}).get("confirm_text"),
                    },
                    "description": "After user approval, call with the exact confirmation phrase.",
                }
            ],
        }
    result = run_profile(db, profile_id, confirm_text=args.get("confirm_text") or "", created_by=_actor(ctx))
    run_ids = result.get("run_ids") or []
    if run_ids:
        result["next_actions"] = [
            {"tool": "ops.inspection.get_run_raw_output", "arguments": {"run_id": run_ids[0]}, "description": "Fetch the first inspection run detail with raw output."},
            {"tool": "ops.inspection.generate_report", "arguments": {"run_id": run_ids[0]}, "description": "Generate an inspection report artifact for this run."},
        ]
    return result


@registry.register(
    name="ops.inspection.profile.retry_issues",
    title="重试未闭环巡检问题",
    description="针对指定巡检方案下未闭环问题的服务器重新执行巡检。需要先预览获取确认短语。",
    scopes=["ops:read", "ops:write"],
    risk="high",
    category="inspection_execute",
    write=True,
    requires_confirmation=True,
    requires_human_approval=True,
    ai_callable=True,
    ai_auto_callable=False,
    data_sensitivity="sensitive",
    output_masking=True,
    related_tools=["ops.inspection.profile.preview", "ops.inspection.get_run_raw_output", "ops.inspection.generate_report"],
    input_schema={
        "type": "object",
        "properties": {
            "profile_id": {"type": "string"},
            "risk_level": {"type": "string", "description": "按风险等级筛选问题：HIGH / MEDIUM / LOW"},
            "status": {"type": "string", "description": "按状态筛选问题：OPEN / IGNORED / FALSE_POSITIVE"},
            "expected_count": {"type": "integer", "minimum": 0},
            "fingerprint": {"type": "string"},
            "confirm_text": {"type": "string", "description": "preview 返回的 RUN 确认短语"},
        },
        "required": ["profile_id"],
        "additionalProperties": False,
    },
)
def profile_retry_issues(args: Dict[str, Any], ctx, db):
    from app.services.inspection_profiles import preview_issue_retry, run_issue_retry

    profile_id = args.get("profile_id") or ""
    risk_level = args.get("risk_level") or ""
    status = args.get("status") or ""

    if not args.get("confirm_text"):
        preview = preview_issue_retry(db, profile_id=profile_id, risk_level=risk_level, status=status)
        return {
            **preview,
            "status": "confirmation_required",
            "next_actions": [
                {
                    "tool": "ops.inspection.profile.retry_issues",
                    "arguments": {
                        "profile_id": profile_id,
                        "risk_level": risk_level,
                        "status": status,
                        "expected_count": preview.get("eligible_count") or 0,
                        "fingerprint": (preview.get("confirmation") or {}).get("fingerprint"),
                        "confirm_text": (preview.get("confirmation") or {}).get("confirm_text"),
                    },
                    "description": "After user approval, call with the exact confirmation phrase.",
                }
            ],
        }

    result = run_issue_retry(
        db,
        profile_id=profile_id,
        confirm_text=args.get("confirm_text") or "",
        created_by=_actor(ctx),
        risk_level=risk_level,
        status=status,
    )
    run_ids = result.get("run_ids") or []
    if run_ids:
        result["next_actions"] = [
            {"tool": "ops.inspection.get_run_raw_output", "arguments": {"run_id": run_ids[0]}, "description": "Fetch the first inspection run detail with raw output."},
            {"tool": "ops.inspection.generate_report", "arguments": {"run_id": run_ids[0]}, "description": "Generate an inspection report artifact for this run."},
        ]
    return result


@registry.register(
    name="ops.inspection.list_item_configs",
    title="查询巡检项目配置",
    description="查询可启用/禁用、可编辑、可调整顺序与规则关联的巡检项目（巡检项）。供 AI 决定要运行哪些巡检项。",
    scopes=["ops:read"],
    risk="low",
    category="inspection_config",
    write=False,
    ai_callable=True,
    ai_auto_callable=True,
    data_sensitivity="internal",
    output_masking=True,
    recommended_use_cases=["巡检项管理", "AI 调整巡检范围"],
    related_tools=["ops.inspection.profile.preview", "ops.inspection.run_server"],
    input_schema={
        "type": "object",
        "properties": {
            "scope_type": {"type": "string", "enum": ["SERVER", "PROJECT", "COMBINED"]},
            "include_disabled": {"type": "boolean"},
        },
        "additionalProperties": False,
    },
)
def list_item_configs(args: Dict[str, Any], ctx, db):
    from app.services.inspection_item_config import list_item_configs as svc
    items = svc(
        db,
        scope_type=args.get("scope_type") or "SERVER",
        include_disabled=bool(args.get("include_disabled", True)),
    )
    return {"items": items, "total": len(items)}


@registry.register(
    name="ops.inspection.get_run_raw_output",
    title="获取巡检记录原始数据",
    description="获取巡检记录的原始巡检项执行数据（raw_output），包含命令输出、结果描述、风险等级和证据快照。",
    scopes=["ops:read"],
    risk="medium",
    category="inspection",
    write=False,
    ai_callable=True,
    ai_auto_callable=True,
    data_sensitivity="sensitive",
    output_masking=True,
    recommended_use_cases=["巡检深度分析", "巡检证据回溯"],
    related_tools=["ops.inspection.list_runs", "ops.inspection.generate_report"],
    input_schema={"type": "object", "properties": {"run_id": {"type": "string"}}, "required": ["run_id"], "additionalProperties": False},
)
def get_run_raw_output(args: Dict[str, Any], ctx, db):
    from app.services.inspection_item_config import get_run_raw_output as svc
    items = svc(db, args.get("run_id") or "")
    return {"items": items, "total": len(items)}


@registry.register(
    name="ops.inspection.generate_report_for_runs",
    title="生成巡检合并报告",
    description="基于多条巡检记录生成一个报告中心制品，适合批量/分组巡检完成后汇总分析。",
    scopes=["ops:read", "audit:read"],
    risk="low",
    category="inspection",
    write=False,
    ai_callable=True,
    ai_auto_callable=False,
    data_sensitivity="internal",
    output_masking=True,
    related_tools=["ops.inspection.run_servers_batch", "ops.inspection.get_run_raw_output", "ops.inspection.list_runs"],
    input_schema={
        "type": "object",
        "properties": {
            "run_ids": {"type": "array", "items": {"type": "string"}, "minItems": 1},
            "format": {"type": "string", "enum": ["json", "md"]},
            "title": {"type": "string"},
        },
        "required": ["run_ids"],
        "additionalProperties": False,
    },
)
def generate_report_for_runs(args: Dict[str, Any], ctx, db):
    from app.services.inspection_center import generate_report_for_runs as svc_generate_report_for_runs
    return svc_generate_report_for_runs(
        db,
        args.get("run_ids") or [],
        fmt=args.get("format") or "md",
        title=args.get("title") or "",
        created_by=_actor(ctx),
    )


@registry.register(
    name="ops.inspection.preview_servers_batch",
    title="预览批量服务器巡检",
    description="执行批量服务器巡检前，解析 server_ids / groups / all_servers 的实际目标、跳过项、批次计划和短中文确认短语。AI/MCP 应先调用本工具，再让用户确认。",
    scopes=["ops:read"],
    risk="low",
    category="inspection",
    write=False,
    ai_callable=True,
    ai_auto_callable=True,
    data_sensitivity="internal",
    output_masking=True,
    related_tools=["ops.list_server_groups", "ops.list_servers", "ops.inspection.run_servers_batch"],
    input_schema={
        "type": "object",
        "properties": {
            "server_ids": {"type": "array", "items": {"type": "string"}, "description": "显式选择的服务器 ID/name 列表。"},
            "groups": {"type": "array", "items": {"type": "string"}, "description": "按分组筛选服务器。"},
            "group": {"type": "string", "description": "单分组快捷字段。"},
            "categories": {"type": "array", "items": {"type": "string"}, "description": "巡检分类编码列表。"},
            "concurrency": {"type": "integer", "minimum": 1, "maximum": 20},
            "batch_size": {"type": "integer", "minimum": 1, "maximum": 20},
            "all_servers": {"type": "boolean"},
            "skip_disabled": {"type": "boolean"},
            "command_timeout_seconds": {"type": "integer", "minimum": 5, "maximum": 300},
            "run_timeout_seconds": {"type": "integer", "minimum": 30, "maximum": 1800},
        },
        "additionalProperties": False,
    },
)
def preview_servers_batch(args: Dict[str, Any], ctx, db):
    preview = _batch_preview(args or {})
    preview["next_actions"] = [
        {
            "tool": "ops.inspection.run_servers_batch",
            "arguments": {
                "server_ids": preview.get("eligible_ids") or [],
                "groups": preview.get("groups") or [],
                "categories": preview.get("categories") or [],
                "concurrency": (preview.get("execution_plan") or {}).get("concurrency"),
                "batch_size": (preview.get("execution_plan") or {}).get("batch_size"),
                "command_timeout_seconds": (preview.get("execution_plan") or {}).get("command_timeout_seconds"),
                "run_timeout_seconds": (preview.get("execution_plan") or {}).get("run_timeout_seconds"),
                "skip_disabled": preview.get("skip_disabled"),
                "all_servers": preview.get("all_servers"),
                "confirm_text": (preview.get("confirmation") or {}).get("confirm_text"),
            },
            "description": "用户确认后，用该中文确认短语执行批量巡检。",
        }
    ]
    return preview


@registry.register(
    name="ops.inspection.run_servers_batch",
    title="批量/按分组执行服务器巡检",
    description="批量执行服务器巡检。执行前请先调用 ops.inspection.preview_servers_batch，使用返回的短中文确认短语。支持按 server_ids / groups / group / all_servers 选择目标。",
    scopes=["ops:read", "ops:write"],
    risk="high",
    category="inspection_execute",
    write=True,
    requires_confirmation=True,
    requires_human_approval=True,
    ai_callable=True,
    ai_auto_callable=False,
    data_sensitivity="sensitive",
    output_masking=True,
    related_tools=["ops.inspection.preview_servers_batch", "ops.list_servers", "ops.list_server_groups", "ops.inspection.run_server"],
    input_schema={
        "type": "object",
        "properties": {
            "server_ids": {"type": "array", "items": {"type": "string"}, "description": "显式选择的服务器 ID/name 列表。"},
            "groups": {"type": "array", "items": {"type": "string"}, "description": "按分组筛选服务器（与 server_ids 可同时传入合并）。"},
            "group": {"type": "string", "description": "单分组快捷字段，等同 groups=[group]。"},
            "categories": {"type": "array", "items": {"type": "string"}, "description": "巡检分类编码列表：LOGIN_SECURITY / ACCOUNT_SECURITY / COMMAND_HISTORY / PROCESS_PORT / FIREWALL / DISK / SERVICE_STATUS / BACKUP"},
            "concurrency": {"type": "integer", "minimum": 1, "maximum": 20},
            "batch_size": {"type": "integer", "minimum": 1, "maximum": 20},
            "all_servers": {"type": "boolean"},
            "skip_disabled": {"type": "boolean"},
            "command_timeout_seconds": {"type": "integer", "minimum": 5, "maximum": 300},
            "run_timeout_seconds": {"type": "integer", "minimum": 30, "maximum": 1800},
            "generate_report": {"type": "boolean"},
            "confirm_text": {"type": "string", "description": "ops.inspection.preview_servers_batch 返回的短中文确认短语，例如 确认巡检 <fingerprint>。"},
        },
        "additionalProperties": False,
    },
)
def run_servers_batch(args: Dict[str, Any], ctx, db):
    from app.services.inspection_center import run_servers_batch_inspection as svc_run_batch
    args = args or {}
    preview = _validate_batch_confirmation(args)
    groups = preview.get("groups") or []
    result = _inspection_followup(svc_run_batch(
        db,
        server_ids=preview.get("eligible_ids") or [],
        categories=preview.get("categories") or [],
        generate_report=bool(args.get("generate_report", False)),
        created_by=_actor(ctx),
        concurrency=(preview.get("execution_plan") or {}).get("concurrency"),
        batch_size=(preview.get("execution_plan") or {}).get("batch_size"),
        command_timeout_seconds=(preview.get("execution_plan") or {}).get("command_timeout_seconds"),
        run_timeout_seconds=(preview.get("execution_plan") or {}).get("run_timeout_seconds"),
        skip_disabled=bool(preview.get("skip_disabled", True)),
        all_servers=False,
        groups=groups or None,
        job_id=getattr(ctx, "job_id", "") or "",
    ))
    result["preview"] = preview
    return result


@registry.register(
    name="ops.inspection.run_security_daily",
    title="执行安全日报巡检",
    description=(
        "单独触发一次每日安全日报巡检（daily security report inspection），不含 daily-vitals 常规巡检；"
        "每日例行请优先使用 ops.inspection.run_daily_vitals 一次完成巡检与安全日报。"
        "现场采集所有已启用安全监控模块服务器的安全日报，每台服务器生成 5 个检查块："
        "aureport 登录记录/登录失败次数/账户变更/fail2ban 封禁/系统负载。"
        "依据阈值评估风险并写入风险台账（SecurityRisk），再聚合归档为每日安全巡检日报到报告中心。"
        "返回逐台采集结果、汇总统计与归档信息。适用于每日例行安全巡检、对指定日期补采、"
        "或排查近期异常登录/暴力破解/封禁情况。"
        "中文关键词：安全日报巡检 / 每日安全巡检 / 采集安全日报 / 安全日报 / 登录失败 / fail2ban。"
    ),
    scopes=["ops:read", "ops:write"],
    risk="medium",
    category="inspection_execute",
    write=True,
    force_taskize=True,
    requires_confirmation=True,
    ai_callable=True,
    ai_auto_callable=False,
    data_sensitivity="internal",
    output_masking=True,
    related_tools=["ops.security_report.summarize", "ops.security_report.collect",
                   "ops.inspection.run_server", "ops.inspection.list_runs", "ops.get_job_status"],
    keywords=["安全日报巡检", "每日安全巡检", "采集安全日报", "安全日报", "登录失败", "fail2ban", "security daily"],
    recommended_use_cases=[
        "每日例行安全巡检：批量采集各服务器登录失败、账户变更、fail2ban 封禁与系统负载",
        "补采历史日期安全日报：report_date 指定 YYYY-MM-DD",
        "排查异常登录/暴力破解：获取逐台登录失败次数、封禁 IP 与高危服务器",
    ],
    example_prompts=[
        "执行一次安全日报巡检并列出高危服务器",
        "采集今天各服务器的安全日报，汇总登录失败与封禁情况",
        "安全日报巡检有哪些服务器失败了",
    ],
    input_schema={
        "type": "object",
        "properties": {
            "report_date": {"type": "string", "description": "采集指定日期 YYYY-MM-DD，缺省=今天"},
            "persist_risks": {"type": "boolean", "default": True,
                              "description": "是否将高风险项写入风险台账"},
            "servers": {"type": "array", "items": {"type": "string"},
                        "description": "指定要采集的服务器名称列表；缺省=所有已启用安全监控的在线服务器"},
            "confirm_text": {"type": "string",
                             "description": "确认短语：CONFIRM ops.inspection.run_security_daily"},
        },
        "additionalProperties": False,
    },
)
def run_security_daily(args: Dict[str, Any], ctx, db):
    from app.services.security_daily import collect_all

    args = args or {}
    report_date = args.get("report_date") or None
    persist_risks = bool(args.get("persist_risks", True))
    servers_arg = args.get("servers")
    server_names = [str(s).strip() for s in servers_arg if str(s).strip()] \
        if isinstance(servers_arg, (list, tuple)) else None
    job_id = getattr(ctx, "job_id", "") or ""
    if job_id:
        from app.services.job_service import update_job_progress
        progress_cb = lambda pct, detail=None: update_job_progress(job_id, pct, detail)  # noqa: E731
    else:
        progress_cb = None
    result = collect_all(db, report_date=report_date, persist_risks=persist_risks,
                         progress_cb=progress_cb, server_names=server_names)
    summary = result.get("summary") or {}
    return {
        "ok": True,
        "report_date": result.get("report_date"),
        "server_count": summary.get("server_count", 0),
        "ok_count": summary.get("ok_count", 0),
        "failed_count": summary.get("failed_count", 0),
        "high_count": summary.get("high_count", 0),
        "medium_count": summary.get("medium_count", 0),
        "login_failures_total": summary.get("login_failures_total", 0),
        "banned_ips_total": summary.get("banned_ips_total", 0),
        "summary": summary,
        "results": result.get("results") or [],
        "archive": result.get("archive") or {},
        "next_actions": [
            {"tool": "ops.security_report.summarize", "arguments": {"report_date": result.get("report_date")},
             "description": "汇总安全日报风险项供 AI 分析。"},
        ],
    }


# 每日综合巡检固定读取 OPS 保存的 daily-vitals 计划配置（分类、阈值、时限、并发）。
_DAILY_VITALS_SCHEDULE_NAME = "daily-vitals"


@registry.register(
    name="ops.inspection.run_daily_vitals",
    title="执行每日综合巡检（合并安全日报）",
    description=(
        "外部定时调用的每日综合巡检入口（daily vitals）。读取 OPS 中保存的 daily-vitals 巡检计划，"
        "执行常规巡检项（进程端口/磁盘/服务状态/内存/备份等），并在同一台服务器的同一次 SSH 登录连接内"
        "合并采集每日安全日报；随后聚合归档为每日安全巡检日报并返回巡检评分、风险等级、安全日报汇总与归档信息。"
        "调用后立即进入统一任务中心异步执行并返回 job_id；请用 ops.wait_job 等待终态，再读取结果。"
        "适用于外部应用（如 OpenClaw）发起每日例行巡检，OPS 本身只保存计划不主动调度。"
        "中文关键词：每日巡检 / 每日综合巡检 / 合并巡检 / 安全日报 / 每日安全巡检 / 服务器每日巡检 / 每日体检 / daily-vitals。"
    ),
    scopes=["ops:read", "ops:write"],
    risk="medium",
    category="inspection_execute",
    write=True,
    force_taskize=True,
    requires_confirmation=True,
    ai_callable=True,
    ai_auto_callable=False,
    data_sensitivity="internal",
    output_masking=True,
    related_tools=["ops.wait_job", "ops.security_report.get_daily_report", "ops.security_report.summarize",
                   "ops.inspection.list_runs", "ops.inspection.get_run_raw_output", "ops.get_job_status"],
    keywords=["每日巡检", "每日综合巡检", "合并巡检", "daily-vitals", "安全日报", "每日安全巡检", "每日体检"],
    recommended_use_cases=[
        "外部应用定时发起每日例行巡检：一次调用完成常规巡检与每日安全日报采集、归档",
        "按天生成每日综合巡检与安全日报：report_date 指定 YYYY-MM-DD",
        "巡检后读取 daily-vitals 评分、风险等级、问题数、登录失败/封禁汇总与报告归档",
    ],
    example_prompts=[
        "触发今天的每日综合巡检并生成安全日报",
        "执行 daily-vitals 每日巡检，完成后汇总巡检评分和安全日报",
        "按已保存的每日巡检计划跑一次，合并采集安全日报",
    ],
    input_schema={
        "type": "object",
        "properties": {
            "report_date": {"type": "string", "description": "安全日报日期 YYYY-MM-DD，缺省=按巡检计划时区的今天"},
            "confirm_text": {"type": "string",
                             "description": "确认短语：CONFIRM ops.inspection.run_daily_vitals"},
        },
        "additionalProperties": False,
    },
)
def run_daily_vitals(args: Dict[str, Any], ctx, db):
    """统一任务中心里执行 daily-vitals + 每日安全日报合并任务。

    仅复用 ctx.job_id 指向的 mcp_tool 任务写进度，不另建内部 scheduler 任务。
    成功/失败由 job_service 根据本函数正常返回或抛异常收口。
    """
    from datetime import datetime as _datetime
    from zoneinfo import ZoneInfo

    from app.db.models import InspectionTierSchedule
    from app.services.inspection_tier_dispatcher import _utcnow, compute_next_run_at, execute_tier

    args = args or {}
    raw_date = args.get("report_date")
    report_date = None
    if raw_date is not None and str(raw_date).strip():
        report_date = str(raw_date).strip()
        try:
            _datetime.strptime(report_date, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(status_code=400, detail="report_date 必须为 YYYY-MM-DD")

    schedule = db.query(InspectionTierSchedule).filter(
        InspectionTierSchedule.name == _DAILY_VITALS_SCHEDULE_NAME
    ).first()
    if schedule is None:
        raise HTTPException(status_code=404, detail=f"未找到名为 {_DAILY_VITALS_SCHEDULE_NAME} 的巡检计划")

    if not report_date:
        try:
            _tz = ZoneInfo(schedule.timezone or "Asia/Shanghai")
        except Exception:
            _tz = ZoneInfo("Asia/Shanghai")
        report_date = _datetime.now(_tz).strftime("%Y-%m-%d")

    job_id = str(getattr(ctx, "job_id", "") or "").strip()
    if not job_id:
        raise HTTPException(status_code=500, detail="统一任务编号缺失，无法执行每日综合巡检")

    actor = _actor(ctx)
    try:
        result = execute_tier(
            schedule,
            job_id=job_id,
            created_by=f"tool:{actor}",
            include_security_daily=True,
            report_date=report_date,
        )
    except Exception as exc:
        try:
            schedule.last_run_at = _utcnow()
            schedule.last_status = "failed"
            schedule.last_error = str(exc)
            schedule.last_run_id = None
            schedule.next_run_at = compute_next_run_at(
                schedule.cron_expression, base=schedule.last_run_at, tz_name=schedule.timezone
            )
            db.commit()
        except Exception:
            db.rollback()
        raise

    finished_at = _utcnow()
    schedule.last_run_at = finished_at
    schedule.last_status = result.get("status")
    schedule.last_error = result.get("error")
    schedule.last_run_id = result.get("run_id")
    schedule.next_run_at = compute_next_run_at(
        schedule.cron_expression, base=finished_at, tz_name=schedule.timezone
    )
    db.commit()

    status = result.get("status")
    sec = result.get("security_daily") if isinstance(result.get("security_daily"), dict) else {}
    sec_summary = sec.get("summary") if isinstance(sec.get("summary"), dict) else {}
    sec_archive = sec.get("archive") if isinstance(sec.get("archive"), dict) else {}
    next_actions = []
    if sec_archive.get("md") or sec_archive.get("html"):
        next_actions.append({
            "tool": "ops.security_report.get_daily_report",
            "arguments": {"report_date": report_date},
            "description": "读取当天已归档的每日安全巡检日报，可下载 HTML/Markdown 附件。",
        })
    if result.get("run_id"):
        next_actions.append({
            "tool": "ops.inspection.get_run_raw_output",
            "arguments": {"run_id": result.get("run_id")},
            "description": "查看主巡检运行的原始命令输出与证据。",
        })

    return {
        "ok": status in ("success", "high_alert"),
        "status": status,
        "schedule_name": schedule.name,
        "tier": result.get("tier", schedule.tier),
        "report_date": report_date,
        "score": result.get("score"),
        "severity": result.get("severity"),
        "reasons": result.get("reasons") or [],
        "server_count": result.get("server_count", 0),
        "category_count": result.get("category_count", 0),
        "issue_count": result.get("issue_count", 0),
        "run_id": result.get("run_id"),
        "run_ids": result.get("run_ids") or [],
        "started_at": result.get("started_at"),
        "finished_at": result.get("finished_at"),
        # 与旧 run_security_daily 返回字段对齐，方便外部应用沿用汇总读取逻辑。
        "ok_count": sec_summary.get("ok_count", 0),
        "failed_count": sec_summary.get("failed_count", 0),
        "high_count": sec_summary.get("high_count", 0),
        "medium_count": sec_summary.get("medium_count", 0),
        "login_failures_total": sec_summary.get("login_failures_total", 0),
        "banned_ips_total": sec_summary.get("banned_ips_total", 0),
        "summary": sec_summary,
        "security_daily": sec,
        "archive": sec_archive,
        "inspection": {k: v for k, v in result.items() if k != "security_daily"},
        "next_actions": next_actions,
    }


# ============ 巡检记录 / 风险问题 清理（解决孤儿 RUNNING 记录 & 风险问题清理） ============

