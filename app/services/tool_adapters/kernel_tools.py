"""Read-only Dirty Wrap (CVE-2026-145930) kernel vulnerability tools.

These tools only gather evidence over SSH (os-release, /proc, modprobe config,
dpkg-query, apt-cache) or read the local exceptions / remediation ledger. They
never modify a host. Kernel changes require explicit human approval via
ops.approval.prepare_kernel_action or ops.approval.prepare_plan.
"""
from __future__ import annotations

from fastapi import HTTPException

from app.services.tool_registry import registry


@registry.register(
    name="ops.kernel.assess_servers",
    title="评估 Dirty Wrap 内核漏洞影响",
    description=(
        "只读采集全部（或指定）服务器的 /etc/os-release、运行内核版本、/proc/modules 中 tls 的状态、"
        "/etc/modprobe.d/dirtywrap.conf 缓解规则、已安装内核包与 apt candidate，逐台评估 Dirty Wrap"
        "（CVE-2026-145930）暴露状态并给出 P0/P1/P2/NONE 风险与是否仍需处置。"
        "status：VULNERABLE（运行内核低于 Debian 修复版本且未装达标内核）、PATCHED_INSTALLED（已装达标内核但"
        "未重启，不算修复）、FIXED_RUNNING（运行内核软件包版本达标）、UNKNOWN。P0=运行内核未修且 tls 已加载；"
        "P1=生产/未知未修；P2=其他未修。关联未过期的处置例外（不改变漏洞状态，只把 requires_action 置 false）。"
        "本工具只读，不安装/重启/写任何主机。中文：内核漏洞评估/Dirty Wrap 核查/内核补丁检查。"
    ),
    scopes=["ops:read", "server:read"],
    risk="low",
    category="server_read",
    keywords=["kernel", "内核", "漏洞", "CVE-2026-145930", "Dirty Wrap", "tls", "内核评估"],
    input_schema={
        "type": "object",
        "properties": {
            "server_names": {
                "type": "array",
                "items": {"type": "string"},
                "description": "可选：仅评估这些服务器（名称/host/短 UUID）；省略=全部启用的服务器资产",
            },
            "include_disabled": {
                "type": "boolean",
                "description": "是否包含已禁用/离线的资产（默认 false）",
            },
            "timeout": {
                "type": "integer",
                "description": "每台主机只读采集命令的超时秒数（5..120，默认 30）",
                "minimum": 5,
                "maximum": 120,
            },
        },
        "additionalProperties": False,
    },
)
def kernel_assess_servers(args, ctx, db):
    from app.services.kernel_security import (
        CVE_ID,
        assess_server_rows,
        risk_sorted,
        summarize_assessments,
    )
    names = args.get("server_names")
    if names is not None and not isinstance(names, list):
        raise HTTPException(status_code=400, detail="server_names 必须是字符串数组")
    timeout = int(args.get("timeout") or 30)
    if timeout < 5 or timeout > 120:
        raise HTTPException(status_code=400, detail="timeout must be 5..120 seconds")
    items = assess_server_rows(
        db,
        [str(n) for n in (names or [])] or None,
        include_disabled=bool(args.get("include_disabled", False)),
        timeout=timeout,
    )
    ordered = risk_sorted(items)
    return {
        "cve_id": CVE_ID,
        "fixed_source_versions": {"bookworm": "6.1.195-1", "trixie": "6.12.122-1"},
        "summary": summarize_assessments(ordered),
        "items": ordered,
        "note": (
            "仅运行内核软件包 Version 达到 Debian 修复门槛才算 FIXED_RUNNING；PATCHED_INSTALLED 仍需重启。"
            "处置下一步：TLS_MITIGATE 缓解 → KERNEL_INSTALL → HOST_REBOOT（单机）→ KERNEL_VERIFY；"
            "均通过 ops.approval.prepare_kernel_action 或 prepare_plan 建单并经独立审批人批准后执行。"
        ),
    }


@registry.register(
    name="ops.kernel.list_exceptions",
    title="查看内核漏洞处置例外",
    description=(
        "查询 Dirty Wrap 内核漏洞的处置例外台账（由已审批的 KERNEL_EXCEPTION 动作写入）。"
        "查询前先自动把已过期的 ACTIVE 例外置为 EXPIRED（到期后漏洞重新计入需处置）。"
        "例外不代表已修复：status 仍为 VULNERABLE/PATCHED_INSTALLED。只读。中文：内核例外/例外台账/风险接受。"
    ),
    scopes=["ops:read", "server:read"],
    risk="low",
    category="server_read",
    keywords=["kernel", "内核", "例外", "exception", "CVE-2026-145930", "台账"],
    input_schema={
        "type": "object",
        "properties": {
            "server_name": {"type": "string", "description": "可选：只看某台服务器"},
            "status": {
                "type": "string",
                "description": "可选状态过滤：ACTIVE / EXPIRED / REVOKED",
            },
        },
        "additionalProperties": False,
    },
)
def kernel_list_exceptions(args, ctx, db):
    from app.db.models import KernelException
    from app.services.kernel_security import CVE_ID, expire_kernel_exceptions
    expired_now = expire_kernel_exceptions(db)
    query = db.query(KernelException).filter(KernelException.cve_id == CVE_ID)
    if args.get("server_name"):
        query = query.filter(KernelException.server_name == str(args["server_name"]))
    if args.get("status"):
        query = query.filter(KernelException.status == str(args["status"]).strip().upper())
    rows = query.order_by(KernelException.due_at.asc()).all()
    return {
        "cve_id": CVE_ID,
        "expired_now": expired_now,
        "total": len(rows),
        "items": [
            {
                "id": row.id,
                "server_name": row.server_name,
                "cve_id": row.cve_id,
                "owner": row.owner,
                "approved_by": row.approved_by,
                "due_at": row.due_at.isoformat() if row.due_at else None,
                "compensating_control": row.compensating_control,
                "reason": row.reason,
                "status": row.status,
                "created_at": row.created_at.isoformat() if row.created_at else None,
                "updated_at": row.updated_at.isoformat() if row.updated_at else None,
            }
            for row in rows
        ],
    }


@registry.register(
    name="ops.kernel.list_events",
    title="查看内核修复执行记录",
    description="读取内核修复动作的执行/失败/回滚记录（KernelRemediationEvent），含动作、状态、审批/计划 ID、操作者与详情。只读。中文：内核修复记录/回滚记录/审计。",
    scopes=["ops:read", "server:read"],
    risk="low",
    category="server_read",
    keywords=["kernel", "内核", "修复记录", "回滚", "remediation", "CVE-2026-145930"],
    input_schema={
        "type": "object",
        "properties": {
            "server_name": {"type": "string", "description": "可选：只看某台服务器"},
            "action_type": {"type": "string", "description": "可选：动作类型过滤（如 KERNEL_INSTALL）"},
            "limit": {"type": "integer", "description": "最多返回条数（1..200，默认 50）", "minimum": 1, "maximum": 200},
        },
        "additionalProperties": False,
    },
)
def kernel_list_events(args, ctx, db):
    from app.db.models import KernelRemediationEvent
    from app.services.kernel_security import CVE_ID
    query = db.query(KernelRemediationEvent).filter(KernelRemediationEvent.cve_id == CVE_ID)
    if args.get("server_name"):
        query = query.filter(KernelRemediationEvent.server_name == str(args["server_name"]))
    if args.get("action_type"):
        query = query.filter(KernelRemediationEvent.action_type == str(args["action_type"]).strip().upper())
    limit = max(1, min(200, int(args.get("limit") or 50)))
    rows = query.order_by(KernelRemediationEvent.created_at.desc()).limit(limit).all()
    return {
        "cve_id": CVE_ID,
        "total": len(rows),
        "items": [
            {
                "id": row.id,
                "server_name": row.server_name,
                "action_type": row.action_type,
                "status": row.status,
                "approval_id": row.approval_id,
                "plan_id": row.plan_id,
                "step_key": row.step_key,
                "operator": row.operator,
                "detail": row.detail or {},
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }
            for row in rows
        ],
    }
