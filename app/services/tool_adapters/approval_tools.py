"""QClaw 多渠道审批 MCP 工具。

注册 ops.routing.* 和 ops.approval.* MCP 工具，供 qclaw 通过 MCP 调用。
这些工具是 qclaw 集成的唯一 OPS 接口，不暴露 deploy:execute / package:write
等原始危险 scope。
"""
from __future__ import annotations

import hashlib
import logging
import os
import secrets
import time
from datetime import datetime, timezone
from typing import Any, Dict
from fastapi import HTTPException

logger = logging.getLogger(__name__)

from app.services.tool_registry import registry
from app.services.message_context import MessageContext, is_unbound_content_sha256, is_valid_content_sha256, message_context_schema, normalize_message_context
from app.services.tool_token import normalize_approver_identities
from app.services.qclaw_routing import (
    resolve_message_target,
    issue_ticket,
    verify_ticket,
    compute_routing_revision,
    _decode_ticket_payload,
    inspect_ticket,
    _extract_routing,
    _extract_approvers,
    _extract_rooms,
    normalize_routing_approvers,
    RoutingOutcome,
)
from app.services.action_approval import ActionApprovalService
from app.services.approval_phrase import PROD_CONFIRM_CLAUSE, build_approval_phrase
from app.db.models import ExecutionPlan, RoutingTicketRef
from app.services.execution_plan import ExecutionPlanService, step_approval_details
from app.services.package_intake import intake_package, list_staging_packages
from app.config.systems import get_all_systems
from app.services.tool_adapters.file_transfer_tools import (
    _remote_file_path,
    _resolve_source,
)
from app.services.package_retention import get_package_retention_policy, inspect_package_file
from app.services.exec_command_policy import (
    is_prod_environment,
    policy_from_settings,
    validate_exec_command,
)
from app.config.servers import resolve_server


def _current_channel_identities(
    identities,
    *,
    channel: str,
    channel_account_id: str,
) -> list[dict[str, str]]:
    normalized = normalize_approver_identities(identities)
    return [
        identity
        for identity in normalized
        if identity["channel"] == channel
        and identity["channel_account_id"] == channel_account_id
    ]


def _effective_approver_identities(
    ctx,
    configured,
    *,
    channel: str,
    channel_account_id: str,
) -> list[dict[str, str]]:
    """系统设置(message_routing.approvers)为审批人唯一来源。

    已彻底移除 token 级 approver_identities 回退。系统配置的原始审批人才可
    审批/自批，请求者==审批者的自批不再被 token 排除。
    """
    try:
        configured_identities = normalize_routing_approvers(configured)
    except ValueError as exc:
        raise HTTPException(
            status_code=403,
            detail=f"Invalid routing approver configuration: {exc}",
        ) from exc
    if not configured_identities:
        return []
    matched = _current_channel_identities(
        configured_identities,
        channel=channel,
        channel_account_id=channel_account_id,
    )
    if not matched:
        raise HTTPException(
            status_code=403,
            detail="No authorized approver is configured for this channel account",
        )
    return matched


def _lookup_approvers(
    ctx,
    system_name: str,
    service_name: str | None = None,
    *,
    channel: str,
    channel_account_id: str,
) -> list[str]:
    """Resolve approvers for one channel account without cross-channel fallback."""
    if not system_name:
        configured = []
    else:
        systems = get_all_systems()
        sys_cfg = systems.get(system_name)
        configured = []
        if sys_cfg:
            try:
                sys_routing = _extract_routing(sys_cfg)
                configured = list(_extract_approvers(sys_routing))
            except ValueError as exc:
                raise HTTPException(
                    status_code=403,
                    detail=f"Invalid routing approver configuration: {exc}",
                ) from exc
    identities = _effective_approver_identities(
        ctx,
        configured,
        channel=channel,
        channel_account_id=channel_account_id,
    )
    return [identity["sender_id"] for identity in identities]


def _resolve_system_rooms(system_name: str) -> list[dict[str, str]]:
    """解析系统级 message_routing.rooms（授权会话绑定）。"""
    if not system_name:
        return []
    sys_cfg = get_all_systems().get(system_name)
    if not sys_cfg:
        return []
    try:
        return list(_extract_rooms(_extract_routing(sys_cfg)))
    except ValueError as exc:
        raise HTTPException(
            status_code=403,
            detail=f"Invalid routing room configuration: {exc}",
        ) from exc


def _enforce_system_room(message_context: MessageContext, system_name: str) -> None:
    """系统级房间作用域：若 message_routing.rooms 指定了会话，则仅这些会话可用。"""
    rooms = _resolve_system_rooms(system_name)
    if not rooms:
        return
    candidate = {
        "channel": message_context.channel,
        "channel_account_id": message_context.channel_account_id,
        "conversation_id": message_context.conversation_id,
    }
    if candidate not in rooms:
        raise HTTPException(
            status_code=403,
            detail="System is not usable in this channel conversation (message_routing.rooms)",
        )


# 顶层「兼容字段」与结构化 message_context 的等价映射。兼容字段是历史调用方的
# 写法；两者同时出现时按值合并即可，不必报错——只要值一致就是纯冗余。
# 2026-09-11 实测：agent 同时传 room_id / event_id / sender_matrix_id 与
# message_context（三者取值与 context 完全相同），被 400 卡断、白跑一轮，
# 因此把「并存即拒绝」改成「一致则合并、真冲突才拒绝」。
_LEGACY_CONTEXT_ALIASES: Dict[str, str] = {
    "room_id": "conversation_id",
    "event_id": "message_id",
    "request_event_id": "message_id",
    "sender_matrix_id": "sender_id",
}
_LEGACY_CONTEXT_FIELDS = tuple(_LEGACY_CONTEXT_ALIASES) + ("content_sha256",)


def _reconcile_legacy_matrix_fields(args: dict, context: MessageContext) -> MessageContext:
    """合并 message_context 与顶层兼容字段，只有真冲突才拒绝。

    - 兼容字段与 message_context 一致，或 message_context 该字段为空 → 采纳之，不报错；
    - 两者取值不一致 → 400 并指名冲突字段（保留「不允许含糊绑定」的安全语义）；
    - content_sha256 允许冗余：以 message_context 内的摘要为准，
      其缺失/未绑定时用顶层提供的合法摘要补全。
    """
    values = context.to_dict()
    conflicts: list[str] = []
    for legacy_key, ctx_key in _LEGACY_CONTEXT_ALIASES.items():
        raw_value = args.get(legacy_key)
        if raw_value is None:
            continue
        legacy_value = str(raw_value).strip()
        if not legacy_value:
            continue
        current = str(values.get(ctx_key) or "").strip()
        if not current:
            values[ctx_key] = legacy_value
        elif current != legacy_value:
            conflicts.append(f"{legacy_key}={legacy_value} 与 message_context.{ctx_key}={current} 不一致")
    digest = str(args.get("content_sha256") or "").strip()
    if (
        digest
        and is_valid_content_sha256(digest)
        and is_unbound_content_sha256(values.get("content_sha256", ""))
    ):
        values["content_sha256"] = digest
    if conflicts:
        raise ValueError(
            "message_context 与兼容字段冲突（"
            + "；".join(conflicts)
            + "）：请只传 message_context（推荐）或只传兼容字段，不要混用不一致的值"
        )
    return MessageContext.from_dict(values)


# ──────────────────────────────────────────────────────────────
# ops.routing.* — 消息路由
# ──────────────────────────────────────────────────────────────

@registry.register(
    name="ops.routing.resolve_message_target",
    title="解析 QClaw 消息路由目标",
    description="将 QClaw 渠道消息确定性路由到 OPS 系统/服务，并签发绑定完整消息上下文的路由票据（同时返回 ticket_ref 短引用）。未显式传 content_sha256 时自动按消息原文（UTF-8）计算，调用方无需本地预计算。prepare_* 的 routing_ticket 建议直接传 ticket_ref：完整票据 800+ 字符，逐字节复述偶发抄写失真会让验签失败。",
    scopes=["ops:read"],
    risk="low",
    category="routing",
    input_schema={
        "type": "object",
        "properties": {
            "message_text": {
                "type": "string",
                "description": (
                    "QClaw 渠道消息原文（照抄，不要改写、摘要或自行拼装服务清单）。"
                    "路由按这段文本判定系统/服务：若其中命中**多个**服务名，将签发系统级票据"
                    "（matched_by=system_keyword_multi_service）并回传 matched_services，"
                    "适合批量发版；只命中一个服务名时才是服务级票据。"
                ),
            },
            "message_context": message_context_schema(),
            "room_id": {
                "type": "string",
                "description": "已弃用兼容字段：Matrix 房间 ID。优先用 message_context；与 message_context 同传时取值必须一致，不一致会被拒绝",
            },
            "event_id": {
                "type": "string",
                "description": "已弃用兼容字段：Matrix 事件 ID。优先用 message_context；与 message_context 同传时取值必须一致，不一致会被拒绝",
            },
            "request_event_id": {
                "type": "string",
                "description": "已弃用兼容字段：Matrix 请求事件 ID。优先用 message_context；与 message_context 同传时取值必须一致，不一致会被拒绝",
            },
            "sender_matrix_id": {
                "type": "string",
                "description": "已弃用兼容字段：Matrix 发起人 ID。优先用 message_context；与 message_context 同传时取值必须一致，不一致会被拒绝",
            },
            "content_sha256": {
                "type": "string",
                "description": "消息内容的 SHA-256（hex 64 位）。可选：未传时 OPS 自动按 message_text 计算。已弃用兼容字段：优先放进 message_context",
            },
        },
        "required": ["message_text"],
        "additionalProperties": False,
    },
)
def routing_resolve_message_target(args, ctx, db):
    message_text = args["message_text"]
    legacy_fields = set(_LEGACY_CONTEXT_FIELDS)
    try:
        if "message_context" in args:
            # 非法摘要先剔除再规范化：调用方可能误把附件路径/文件名/包校验值
            # 当作 content_sha256 传入（zeroclaw 2026-09-01 实测案例），旧规则
            # 下的这种请求不应被 400 卡断——忽略垃圾值，走自动补算。
            raw_context = dict(args["message_context"])
            raw_digest = str(raw_context.get("content_sha256") or "").strip()
            if raw_digest and not is_valid_content_sha256(raw_digest):
                raw_context.pop("content_sha256", None)
            # 兼容字段可并存：一致则合并，冲突才 400（见 _reconcile_legacy_matrix_fields）
            message_context = _reconcile_legacy_matrix_fields(
                args, normalize_message_context(raw_context)
            )
            # 缺 content_sha256（或占位值）时自动按消息原文计算：
            # 票据绑定的摘要即 OPS 实际路由的消息文本，agent 无需本地预计算
            # SHA-256（多端 hex 大小写/编码差异是常见阻断源）。
            if is_unbound_content_sha256(message_context.content_sha256):
                message_context = MessageContext(
                    channel=message_context.channel,
                    channel_account_id=message_context.channel_account_id,
                    conversation_id=message_context.conversation_id,
                    message_id=message_context.message_id,
                    sender_id=message_context.sender_id,
                    content_sha256=hashlib.sha256(
                        message_text.encode("utf-8")
                    ).hexdigest(),
                )
        else:
            legacy_context = {
                key: args[key]
                for key in legacy_fields
                if key in args
            }
            # 同上：顶层兼容字段的垃圾摘要直接忽略，走自动补算
            legacy_digest = str(legacy_context.get("content_sha256") or "").strip()
            if legacy_digest and not is_valid_content_sha256(legacy_digest):
                legacy_context.pop("content_sha256", None)
            if not legacy_context.get("content_sha256"):
                legacy_context["content_sha256"] = hashlib.sha256(
                    message_text.encode("utf-8")
                ).hexdigest()
            message_context = normalize_message_context(legacy_context)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # 获取所有系统配置
    systems_dict = get_all_systems()
    systems = [
        {**system, "name": system.get("name") or name}
        for name, system in systems_dict.items()
    ]

    # 解析路由
    try:
        decision = resolve_message_target(message_text, systems)
    except ValueError as exc:
        raise HTTPException(
            status_code=403,
            detail=f"Invalid routing approver configuration: {exc}",
        ) from exc

    configured_identities = [dict(item) for item in decision.approvers]
    effective_identities: list[dict[str, str]] = []
    if decision.outcome == RoutingOutcome.RESOLVED:
        effective_identities = _effective_approver_identities(
            ctx,
            configured_identities,
            channel=message_context.channel,
            channel_account_id=message_context.channel_account_id,
        )
    approver_sender_ids = [item["sender_id"] for item in effective_identities]
    approver_actor_keys = [
        f'{item["channel"]}:{item["channel_account_id"]}:{item["sender_id"]}'
        for item in effective_identities
    ]

    if decision.outcome != RoutingOutcome.RESOLVED:
        return {
            "outcome": decision.outcome.value,
            "system_name": None,
            "service_name": None,
            "matched_by": None,
            "candidates": list(decision.candidates),
            "message_context": message_context.to_dict(),
            "configured_approver_identities": configured_identities,
            "approver_identities": [],
            "approver_actor_keys": [],
            "approvers": [],
            "ticket": None,
            "ticket_digest": None,
            "ticket_ref": None,
            "routing_config_revision": decision.routing_config_revision,
        }

    # 签发路由票据
    ticket = issue_ticket(
        message_context=message_context,
        system_name=decision.system_name,
        service_name=decision.service_name,
        routing_config_revision=decision.routing_config_revision,
    )
    # 登记短引用：agent 要在 resolve → prepare 之间搬运票据，而 800+ 字符的不透明串
    # 逐字节复述偶发抄写失真（见 app/db/models.RoutingTicketRef）。登记失败不阻断签发，
    # 退化成"照抄完整票据"的老路径。
    ticket_ref = None
    if db is not None:
        try:
            ticket_ref = _issue_ticket_ref(db, ticket.ticket, ticket.expires_at)
        except Exception as exc:  # pragma: no cover - 仅 DB 异常时触发
            logger.warning("routing ticket ref registration failed: %s", exc)

    # 房间作用域提前显式化：prepare_plan/prepare_exec 会按 message_routing.rooms
    # 硬校验并 403。若此处不点明「当前会话不在授权房间内」，调用方会先拿到票据、
    # 再在下一步被拒（2026-09-11 实测：agent 因此在测试房白跑一轮）。
    allowed_rooms = _resolve_system_rooms(decision.system_name)
    room_scope_ok = not allowed_rooms or {
        "channel": message_context.channel,
        "channel_account_id": message_context.channel_account_id,
        "conversation_id": message_context.conversation_id,
    } in allowed_rooms
    if ticket_ref:
        next_step = (
            "票据已签发（15 分钟内有效）。请在同一轮内立即调用 "
            "ops.approval.prepare_plan：message_context 原样回传本结果的 "
            f"message_context（勿改任何字段）、routing_ticket={ticket_ref} "
            "（**就照抄这一串短引用**，OPS 会查表还原票据，校验与完整票据完全一致；"
            "不要再去抄 800 字符的完整 ticket——逐字节复述长串偶发抄错会直接验签失败）、"
            "system_name=本结果 system_name、environment、steps、policy。"
            "不要在两步之间停下回复用户。"
        )
    else:
        next_step = (
            "票据已签发（15 分钟内有效）。请在同一轮内立即调用 "
            "ops.approval.prepare_plan：message_context 原样回传本结果的 "
            "message_context（勿改任何字段）、routing_ticket=本结果 ticket、"
            "system_name=本结果 system_name、environment、steps、policy。"
            "不要在两步之间停下回复用户。"
        )
    if decision.service_name:
        next_step += (
            f" 本票据绑定 service_name={decision.service_name!r}：prepare_* 要么原样传该值，"
            "要么**不传** service_name（不传时票据自动沿用绑定值，走系统级计划）；"
            "传成别的服务名会被判为「绑定了另一个消息目标」而 403。多服务任务请不传 service_name。"
        )
    if len(decision.matched_services) >= 2:
        next_step += (
            " 本消息提到多个服务（" + "、".join(decision.matched_services) + "）："
            "已按**系统级**签发票据，批量操作请**不要**传顶层 service_name。"
            "改为**每个服务各建一个 step**：step_key 唯一、parameters.service_name=该服务、"
            "parameters.targets=该服务的服务器（两台都发就都列上），并用 dependencies 串成先后顺序"
            "（step-2 的 dependencies=[\"step-1\"]）。执行器按步骤读取 parameters.service_name，"
            "因此一个计划即可批量发版多个服务。"
        )
    if not room_scope_ok:
        next_step += (
            " ⚠️ 但当前会话不在该系统授权房间内（message_routing.rooms）："
            "prepare_plan/prepare_exec 会被拒绝（403）。请先告知用户在授权房间发起，"
            "或由管理员把本会话加入该系统 message_routing.rooms。"
        )

    return {
        "outcome": decision.outcome.value,
        "system_name": decision.system_name,
        "service_name": decision.service_name,
        "matched_by": decision.matched_by,
        "matched_services": list(decision.matched_services),
        "candidates": list(decision.candidates),
        "message_context": message_context.to_dict(),
        "configured_approver_identities": configured_identities,
        "approver_identities": effective_identities,
        "approver_actor_keys": approver_actor_keys,
        "approvers": approver_sender_ids,
        "allowed_rooms": allowed_rooms,
        "room_scope_ok": room_scope_ok,
        "ticket": ticket.ticket,
        "ticket_digest": ticket.digest,
        "ticket_ref": ticket_ref,
        "routing_config_revision": decision.routing_config_revision,
        "next_step": next_step,
    }


# ──────────────────────────────────────────────────────────────
# ops.approval.prepare_* — 准备审批工单
# ──────────────────────────────────────────────────────────────

def _common_prepare_schema() -> dict:
    """prepare_* 工具的公共输入 schema。"""
    return {
        "type": "object",
        "properties": {
            "message_context": message_context_schema(),
            "routing_ticket": {
                "type": "string",
                "description": (
                    "签名路由票据，或它的短引用（推荐）。短引用形如 "
                    "ref:xxxxxxxxxxxxxxxxxxxxxx（约 26 字符），即 resolve 结果里的 ticket_ref；"
                    "OPS 查表还原票据后做**完全相同**的校验（签名/过期/消息上下文/系统/服务）。"
                    "优先用短引用：完整票据 800+ 字符，逐字节复述偶发抄写失真"
                    "（2026-09-16 实测 5 次里 4 次把 1 个字符抄错）会让验签失败。"
                ),
            },
            "room_id": {"type": "string", "description": "已弃用兼容字段：Matrix 房间 ID。优先用 message_context；同传时取值必须一致"},
            "request_event_id": {"type": "string", "description": "已弃用兼容字段：Matrix 请求事件 ID。优先用 message_context；同传时取值必须一致"},
            "event_id": {"type": "string", "description": "已弃用兼容字段：Matrix 事件 ID。优先用 message_context；同传时取值必须一致"},
            "sender_matrix_id": {"type": "string", "description": "已弃用兼容字段：Matrix 发起人 ID。优先用 message_context；同传时取值必须一致"},
            "content_sha256": {"type": "string", "description": "已弃用兼容字段：消息内容 SHA-256。优先放进 message_context，或留空由票据反填"},
            "system_name": {"type": "string", "description": "目标系统名"},
            "service_name": {"type": "string", "description": "目标服务名（可选）。若传则必须与路由票据绑定的 service_name 完全一致，否则票据被判为「绑定了另一个消息目标」而 403；多服务/系统级计划请留空（留空时票据自动沿用其绑定服务）"},
            "environment": {"type": "string", "description": "环境（test/staging/prod）"},
            "ai_reason": {"type": "string", "description": "AI 建议此操作的理由"},
        },
        "required": [
            "routing_ticket",
            "system_name",
            "environment",
        ],
        "additionalProperties": False,
    }


# 动作类型 → 中文动词（reply_template 步骤摘要用，与 approval_phrase 保持一致）
_STEP_VERBS = {
    "RELEASE": "发布",
    "SERVICE_CONTROL": "服务控制",
    "HEALTH_CHECK": "健康检查",
    "FILE_UPLOAD": "上传制品",
    "ROLLBACK": "回滚",
    "DML": "SQL变更",
    "PACKAGE_CLEANUP": "包清理",
    "MATRIX_PULL": "拉取附件",
    "EXEC_REMOTE": "远程命令",
    "TLS_MITIGATE": "TLS缓解",
    "KERNEL_INSTALL": "内核安装",
    "HOST_REBOOT": "主机重启",
    "KERNEL_VERIFY": "内核验证",
    "KERNEL_ROLLBACK": "内核回滚",
    "MITIGATION_REMOVE": "移除TLS缓解",
    "KERNEL_EXCEPTION": "内核例外登记",
}


def _reuse_short_code(
    short_code: str,
    *,
    action_types,
    system_name: str,
    environment: str,
    digest: str,
) -> str:
    """幂等复用既有待审批对象时，补齐服务层约定不返回的确认短语。

    ActionApprovalService.prepare / ExecutionPlanService.prepare 在命中相同
    digest 的 PENDING 对象时返回空短语（见两者 `return existing, ""`）。但回执
    必须让审批人能照抄短语，否则复用场景下卡片不可用（短语位置为空）。

    短语是确定性派生（action_types + system_name + environment + digest），
    因此按既有 digest 复现与原签发结果完全一致，仍能对上库里的
    approval_code_hash，也不放宽任何校验（一次性/15 分钟/房间+事件绑定不变）。
    """
    if short_code or not digest:
        return short_code
    return build_approval_phrase(
        action_types=list(action_types or []),
        system_name=system_name,
        environment=environment,
        digest=digest,
    )


def _prod_confirm_clause(db, environment: str) -> str:
    """生产环境必须随短语一起给出的额外确认从句；非生产/开关关闭时为空串。

    第 4 层（strict_prod_confirmation）。回执模板据此把「批准 <短语> <从句>」
    作为可整行照抄的审批行；执行入口 consume 会独立强制该从句。
    """
    from app.services.tool_policy import strict_prod_confirmation_required

    return PROD_CONFIRM_CLAUSE if strict_prod_confirmation_required(db, environment) else ""


def _approval_reply_template(
    *,
    kind: str,
    status: str,
    object_id: str,
    short_code: str,
    system_name: str,
    service_name: str,
    environment: str,
    targets,
    expires_at,
    steps=None,
    approvers=None,
    package_size_bytes=None,
    package_sha256: str = "",
    command_block: str = "",
    command_sha256: str = "",
    exec_mode: str = "",
    exec_template_id: str = "",
    exec_timeout_seconds: int = 0,
    risk_notes=None,
    prod_confirm_text: str = "",
    extra_note_lines=None,
) -> str:
    """生成固定格式的中文 Markdown 审批回执（Agent 直接转发，禁止自由发挥）。

    责任分配：OPS 是格式的唯一事实源——结构化字段供 Agent 程序化消费，
    reply_template 供 Agent 原样展示到房间（Matrix msgtype=m.text 可直接使用）。
    单独的可复制审批行（```text 批准 <短码>```）在消息末尾。
    """
    from datetime import datetime, timezone, timedelta

    def _fmt_expiry(value) -> str:
        if not value:
            return "-"
        try:
            dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
        except ValueError:
            return str(value)
        beijing = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
        beijing = beijing.astimezone(timezone(timedelta(hours=8)))
        return beijing.strftime("%Y-%m-%d %H:%M:%S") + "（北京时间）"

    steps = steps or []
    # 目标兜底：服务级计划（SERVICE_CONTROL 等）的目标服务器写在**步骤参数**里，
    # plan.targets 通常为空。此前只读 plan.targets，回执里恒缺「目标」行，Agent
    # 只能自己再发一条消息复述目标机（2026-09-28 实测的房间第二条消息）。
    if not targets and steps:
        collected: list[str] = []
        for _s in steps:
            _action = _s.get("action_type") if isinstance(_s, dict) else getattr(_s, "action_type", "")
            _params = _s.get("parameters") if isinstance(_s, dict) else getattr(_s, "parameters", None)
            try:
                _details = step_approval_details(str(_action or ""), _params, None) or {}
            except Exception:
                _details = {}
            for _t in (_details.get("targets") or []):
                _t = str(_t)
                if _t and _t not in collected:
                    collected.append(_t)
        targets = collected
    if steps:
        step_line = " → ".join(
            _STEP_VERBS.get(str(s.get("action_type") or s.get("action_type")).strip().upper()
                            if isinstance(s, dict) else str(getattr(s, "action_type", "")),
                            str(getattr(s, "action_type", "")) if not isinstance(s, dict) else "")
            for s in steps
        )
    else:
        step_line = ""

    noun = "执行计划" if kind == "plan" else "工单"
    lines = [
        f"OPS 审批{noun}已创建，当前状态：`{status}`",
        "",
        f"- {('计划' if kind == 'plan' else '工单')} ID：`{object_id}`",
        f"- 确认短语：`{short_code}`",
    ]
    if approvers:
        # 2026-10-19：审批人渲染成 matrix.to 链接（Element 会按「提及自己」处理并推送），
        # 纯文本 `@id` 不产生 m.mentions，审批人只能靠人盯房间。
        _links: list[str] = []
        for _a in approvers:
            _mid = _matrix_id_of(_a)
            _label = _display_approver(_a)
            _links.append(f"[{_label}](https://matrix.to/#/{_mid})" if _mid.startswith("@") else _label)
        lines.append(f"- 指定审批人：{'、'.join(_links)}")
    if service_name:
        lines.append(f"- 服务：`{service_name}`")
    if system_name:
        lines.append(f"- 系统：`{system_name}`")
    if environment:
        lines.append(f"- 环境：`{environment}`")
    if targets:
        lines.append(f"- 目标：`{', '.join(list(targets))}`")
    if step_line:
        lines.append(f"- 步骤：{step_line}")
    if package_size_bytes:
        lines.append(f"- 包大小：`{int(package_size_bytes):,} bytes`")
    if package_sha256:
        lines.append(f"- SHA256：`{package_sha256}`")
    if command_block:
        mode_label = exec_mode or "allowlist"
        mode_suffix = f"（模板 `{exec_template_id}`）" if exec_template_id else ""
        lines.append(f"- 执行模式：`{mode_label}`{mode_suffix}")
        if command_sha256:
            lines.append(f"- 命令 SHA256：`{command_sha256}`")
        if exec_timeout_seconds:
            lines.append(f"- 单机超时：`{int(exec_timeout_seconds)}s`")
        lines.append("- 风险：**高** —— 将在目标服务器执行 shell 命令，**不可自动回滚、不自动重试**")
        for note in (risk_notes or []):
            lines.append(f"  - 提示：{note}")
    lines.append(f"- 有效期至：`{_fmt_expiry(expires_at)}`")
    for _extra in (extra_note_lines or []):
        _extra_line = str(_extra or "").rstrip()
        if _extra_line:
            lines.append(_extra_line)
    if prod_confirm_text:
        lines.append(
            f"- 生产环境额外确认：`{prod_confirm_text}`（第 4 层防护，"
            "必须与确认短语写在**同一条**消息里，缺一不可）"
        )
    if command_block:
        lines += [
            "",
            "将执行的命令（**逐字**，审批通过后原样执行）：",
            "",
            "```bash",
            command_block,
            "```",
        ]
    approve_line = f"批准 {short_code}"
    if prod_confirm_text:
        approve_line = f"{approve_line} {prod_confirm_text}"
    lines += [
        "",
        "请指定审批人回复：",
        "",
        "```text",
        approve_line,
        "```",
    ]
    return "\n".join(lines)


def _display_approver(value: str) -> str:
    """通道身份 → 人名展示。

    matrix:default:@jun:hubtel.xyz → Jun（@jun:hubtel.xyz）
    @jack.han:hubtel.xyz            → Jack.han（@jack.han:hubtel.xyz）
    admin / matrix:default:u-1     → 原样（无 Matrix 格式可解析）
    保留完整 ID 括注——审计场景人名与身份都可见，不丢证据。
    """
    raw = str(value or "").strip()
    if not raw:
        return "-"
    # 剥通道前缀 matrix:default:
    mx = raw
    if mx.startswith("matrix:"):
        parts = mx.split(":", 2)
        if len(parts) == 3:
            mx = parts[2]
    if not (mx.startswith("@") and ":" in mx):
        return raw  # 非标准 Matrix 身份——原样
    local = mx[1:].split(":", 1)[0]
    if not local:
        return raw
    human = local.replace(".", " ").replace("_", " ").strip().capitalize()
    return f"{human}（{mx}）"


def _matrix_id_of(value: str) -> str:
    """通道身份 → 裸 Matrix ID（2026-10-19 追加）。

    ``matrix:default:@jack.han:hubtel.xyz`` → ``@jack.han:hubtel.xyz``；
    非 Matrix 身份（``admin`` / ``u-1``）原样返回，供 ``reply_mentions`` 与
    matrix.to 链接使用——纯文本 ``@id`` 不会产生 ``m.mentions``，审批人收不到推送。
    """
    raw = str(value or "").strip()
    if raw.startswith("matrix:"):
        parts = raw.split(":", 2)
        if len(parts) == 3:
            return parts[2].strip()
    return raw


def _execution_reply_template(plan) -> str:
    """执行完成后的固定格式回执（Agent 原样转发，禁止自由发挥/重复播报过程）。

    与 prepare 的 _approval_reply_template 同一责任分配：OPS 是格式唯一事实源。
    内容收敛原则：只报结果态（每步骤一行 ✅/❌），不报过程流水（中间轮询/
    重试/房间扫描等由 Agent 自行消化，不进房间消息）。
    自审批授权由模板自行标注（临时自审批授权），Agent 不得再改写人名或
    附加自己的标注。
    """
    steps = plan.steps or []
    step_lines = []
    for s in steps:
        verb = _STEP_VERBS.get(str(s.action_type or "").strip().upper(), s.action_type or "步骤")
        mark = "✅" if s.status == "SUCCEEDED" else ("❌" if s.status in ("FAILED", "SKIPPED") else "⏳")
        line = f"- {verb} {mark} `{s.status}`"
        # 结果摘要取第一行且截断——完整 result 在结构化字段里，房间消息不刷屏
        result_text = ""
        try:
            import json as _json
            raw = s.result
            if isinstance(raw, str):
                try:
                    raw = _json.loads(raw)
                except Exception:
                    pass
            if isinstance(raw, dict):
                for key in ("summary", "message", "detail", "error", "output"):
                    v = raw.get(key)
                    if v:
                        result_text = str(v)
                        break
                if not result_text:
                    result_text = _json.dumps(raw, ensure_ascii=False)
            elif raw is not None:
                result_text = str(raw)
        except Exception:
            result_text = ""
        # error_message 优先于 result 摘要：失败步骤必须展示失败原因（多目标失败时
        # 该文案已点名是哪台机器、哪条命令报错，见 plan_executor 失败传播）
        if s.error_message:
            result_text = s.error_message
        if result_text:
            # 空白文本（" " / "\n"）strip 后 splitlines 为空列表——防 IndexError
            stripped = result_text.strip()
            if stripped:
                line += f"：{stripped.splitlines()[0][:120]}"
        step_lines.append(line)

    status_emoji = {"SUCCEEDED": "✅", "FAILED": "❌", "PARTIAL_FAILED": "⚠️"}.get(plan.status, "⏳")
    approver_display = _display_approver(plan.approved_by or "")
    if plan.temporary_grant_id:
        approver_display += "（临时自审批授权）"
    lines = [
        f"{status_emoji} 执行{'成功完成' if plan.status == 'SUCCEEDED' else '已结束'}",
        "",
        f"计划 `{plan.id[:8]}...` {plan.status}（{len(steps)} 步骤）",
        "",
        *step_lines,
        "",
        f"审批人：{approver_display}｜审计 ID {plan.id}",
    ]
    if plan.system_name:
        scope = f"{plan.system_name}"
        if plan.service_name:
            scope += f"/{plan.service_name}"
        if plan.environment:
            scope += f"（{plan.environment}）"
        lines.append(f"对象：`{scope}`")
    if plan.failure_reason:
        lines.append(f"失败原因：`{plan.failure_reason[:200]}`")
    lines.append("")
    lines.append("（过程细节已收敛，如需完整证据链：审计页 → 操作链路回放）")
    return "\n".join(lines)


def _action_reply_template(approval) -> str:
    """单动作工单执行完成后的固定格式回执（Agent 原样转发，禁止自由发挥）。

    与 _execution_reply_template 同一责任分配与收敛原则：只报结果态（动作 ✅/❌ +
    摘要首行截断 120 字），逐目标 stdout/stderr 留在结构化字段与审计链路里。

    2026-09-28 补：action 路径（SERVICE_CONTROL / EXEC_REMOTE / FILE_UPLOAD …，由
    ops.approval.execute 消费）此前**没有**回执模板，Agent 只能把整个响应（消息上下文
    + execution_result 逐目标明细 + 目标机 + 命令）自己组织成房间消息，表现为
    「又回退到全部返回」。此处与计划路径（_execution_reply_template）对齐。
    """
    action_type = str(getattr(approval, "action_type", "") or "").strip().upper()
    verb = _STEP_VERBS.get(action_type, action_type or "操作")
    status = str(getattr(approval, "status", "") or "")
    mark = "✅" if status == "SUCCEEDED" else ("❌" if status in ("FAILED", "REJECTED", "EXPIRED") else "⏳")
    failure = str(getattr(approval, "failure_reason", "") or "")
    result_text = ""
    raw = getattr(approval, "execution_result", None)
    if isinstance(raw, str):
        try:
            import json as _json
            raw = _json.loads(raw)
        except Exception:
            result_text = raw
    if isinstance(raw, dict) and not result_text:
        for key in ("message", "summary", "detail", "error"):
            if raw.get(key):
                result_text = str(raw[key])
                break
        inner = raw.get("result")
        if not result_text and isinstance(inner, dict):
            for key in ("message", "summary", "detail", "error"):
                if inner.get(key):
                    result_text = str(inner[key])
                    break
    elif raw is not None and not result_text:
        result_text = str(raw)
    if failure:
        result_text = failure

    line = f"- {verb} {mark} `{status}`"
    stripped = result_text.strip()
    if stripped:
        line += f"：{stripped.splitlines()[0][:120]}"

    status_emoji = {"SUCCEEDED": "✅", "FAILED": "❌"}.get(status, "⏳")
    approver_display = _display_approver(getattr(approval, "approved_by", "") or "")
    if getattr(approval, "temporary_grant_id", None):
        approver_display += "（临时自审批授权）"
    approval_id = str(getattr(approval, "id", "") or "")
    lines = [
        f"{status_emoji} 执行{'成功完成' if status == 'SUCCEEDED' else '已结束'}",
        "",
        f"工单 `{approval_id[:8]}...` {status}",
        "",
        line,
        "",
        f"审批人：{approver_display}｜审计 ID {approval_id}",
    ]
    system_name = getattr(approval, "system_name", "") or ""
    if system_name:
        scope = f"{system_name}"
        service_name = getattr(approval, "service_name", "") or ""
        environment = getattr(approval, "environment", "") or ""
        if service_name:
            scope += f"/{service_name}"
        if environment:
            scope += f"（{environment}）"
        lines.append(f"对象：`{scope}`")
    if failure:
        lines.append(f"失败原因：`{failure[:200]}`")
    lines.append("")
    lines.append("（过程细节已收敛，如需完整证据链：审计页 → 操作链路回放）")
    return "\n".join(lines)


def _ticket_failure_reason(
    routing_ticket: str,
    context: MessageContext,
    system_name: str | None,
    service_name: str | None,
) -> str:
    """票据校验失败时给出可定位的具体原因。

    原错误信息把「无效/过期/绑定到另一个目标」三种可能混在一句里，调用方（尤其是
    AI 客户端）无法判断该改哪个字段，只能反复重试。这里解码票据后逐字段比对，
    明确指出是哪个字段不一致、分别是什么值。
    """
    payload, failure = inspect_ticket(routing_ticket)
    if not isinstance(payload, dict):
        # 分诊：签名不符最常见的原因是「抄写失真」——票据是 800+ 字符的不透明
        # base64，调用方逐字节复述时偶发改写（2026-09-16 实测 5 次里 4 次在固定
        # 偏移把 1 个字符抄错）。笼统的"无法解析"会让调用方反复重抄同一串长票据，
        # 所以这里必须给出可自愈的动作：改用 resolve 返回的短引用。
        if failure == "signature":
            return (
                "票据签名校验未通过：内容与 OPS 签发的不一致。最常见原因是搬运 "
                "800+ 字符的完整票据时被抄错 1 个字符（实测在固定偏移把 `d` 写成 `:`）；"
                "也可能是签名密钥轮换后的旧票据。**不要逐字节重抄长票据**——"
                "改用 ref 短引用：重新调用 ops.routing.resolve_message_target，"
                "把返回的 ticket_ref（形如 ref:xxxxxxxx，约 26 字符）原样传给 routing_ticket"
            )
        if failure == "format":
            return (
                "票据格式非法（应为「payload.签名」两段）：可能被截断、被 Markdown 改写，"
                "或根本不是票据。请改用 resolve 返回的 ticket_ref 短引用（见上）"
            )
        if failure == "decode":
            return (
                "票据 payload 无法解码（base64/JSON 损坏）：请改用 resolve 返回的 "
                "ticket_ref 短引用，或重新调用 ops.routing.resolve_message_target 取新票据"
            )
        return "票据为空：请传 resolve 返回的 ticket_ref 短引用或完整 ticket"

    problems: list[str] = []

    expires_raw = str(payload.get("expires_at") or "")
    try:
        expires_at = datetime.fromisoformat(expires_raw)
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) > expires_at:
            problems.append(f"票据已过期（expires_at={expires_raw}）")
    except Exception:
        problems.append("票据缺少可解析的 expires_at，无法确认有效期")

    bound = payload.get("message_context")
    current = context.to_dict()
    if bound != current:
        if isinstance(bound, dict):
            diff = [
                f"{key}: 票据={bound.get(key)!r} 请求={current.get(key)!r}"
                for key in current
                if bound.get(key) != current.get(key)
            ]
            problems.append("消息上下文不一致（" + "；".join(diff) + "）")
        else:
            problems.append("票据未绑定消息上下文")

    if payload.get("system_name") != system_name:
        problems.append(
            f"system_name 不一致：票据={payload.get('system_name')!r} 请求={system_name!r}"
        )
    if payload.get("service_name") != service_name:
        problems.append(
            f"service_name 不一致：票据={payload.get('service_name')!r} 请求={service_name!r}"
            "（服务级票据只能用于该服务；多服务或系统级计划请**不要**传 service_name，"
            "不传时票据会自动沿用其绑定值）"
        )

    if not problems:
        problems.append("签名校验未通过（票据可能被改写，或 OPS 签名密钥已轮换）")
    return "；".join(problems)


def _routing_systems() -> list[dict]:
    return [
        {**system, "name": system.get("name") or name}
        for name, system in get_all_systems().items()
    ]


# ──────────────────────────────────────────────────────────────
# 票据短引用：ref:<token> → 已签名票据（服务端查表）
# ──────────────────────────────────────────────────────────────
# 动机见 app/db/models.RoutingTicketRef：调用方必须原样搬运 800+ 字符的不透明
# base64，逐字节复述偶发失真（2026-09-16 实测 4/5 次抄错 1 个字符）。短引用只是
# 查表键，取回票据后仍走完全相同的 verify_ticket 硬校验，不放松任何安全边界。
TICKET_REF_PREFIX = "ref:"


def _naive_utc(value: datetime | None) -> datetime | None:
    """把可能带时区的时间转成模型里统一的「朴素 UTC」。"""
    if value is None:
        return None
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _purge_expired_ticket_refs(db) -> None:
    """清理过期引用（票据有效性由 verify_ticket 按票据自身判定，这里只防表膨胀）。"""
    if db is None:
        return
    try:
        db.query(RoutingTicketRef).filter(
            RoutingTicketRef.expires_at < _naive_utc(datetime.now(timezone.utc))
        ).delete(synchronize_session=False)
    except Exception:  # pragma: no cover - 清理失败不影响主流程
        db.rollback()


def _issue_ticket_ref(db, ticket: str, expires_at: datetime | None) -> str:
    """为刚签发的票据登记短引用，返回形如 ref:<token> 的字符串。"""
    token = secrets.token_urlsafe(16)  # 22 字符 / 128 bit 随机，不可枚举
    _purge_expired_ticket_refs(db)
    now = _naive_utc(datetime.now(timezone.utc))
    db.add(
        RoutingTicketRef(
            ref=token,
            ticket=ticket,
            expires_at=_naive_utc(expires_at) or now,
            created_at=now,
        )
    )
    db.commit()
    return f"{TICKET_REF_PREFIX}{token}"


def _lookup_ticket_ref(db, value: str) -> str | None:
    """把 ref:<token> 还原成已签发票据；未知/过期返回 None。

    即使这里漏判过期，取回票据后 verify_ticket 仍会按票据自身 expires_at 判过期，
    安全判定不依赖这张表。
    """
    token = value[len(TICKET_REF_PREFIX):].strip()
    if not token:
        return None
    row = db.query(RoutingTicketRef).filter(RoutingTicketRef.ref == token).first()
    if row is None:
        return None
    if row.expires_at is not None and row.expires_at < _naive_utc(datetime.now(timezone.utc)):
        db.delete(row)
        db.commit()
        return None
    return row.ticket


def _validated_prepare_ticket(args, ctx, db=None):
    """Validate a prepare request before any approval or plan is created.

    routing_ticket 既可以是完整签名票据，也可以是 resolve 返回的短引用
    （ref:<token>）：后者由 OPS 查表还原票据，之后走**完全相同**的校验路径。
    """
    if "routing_config_revision" in args or "routing_ticket_digest" in args:
        raise HTTPException(
            status_code=400,
            detail="routing revision and ticket digest are computed by OPS",
        )

    legacy_fields = set(_LEGACY_CONTEXT_FIELDS)
    try:
        if "message_context" in args:
            # 非法摘要（附件路径/文件名等误传）剔除后再构造，走票据反填
            raw_context = dict(args["message_context"])
            raw_digest = str(raw_context.get("content_sha256") or "").strip()
            if raw_digest and not is_valid_content_sha256(raw_digest):
                raw_context.pop("content_sha256", None)
            # 兼容字段可并存：一致则合并，冲突才 400（见 _reconcile_legacy_matrix_fields）
            context = _reconcile_legacy_matrix_fields(
                args, MessageContext.from_dict(raw_context)
            )
        else:
            legacy_context = {key: args[key] for key in legacy_fields if key in args}
            legacy_digest = str(legacy_context.get("content_sha256") or "").strip()
            if legacy_digest and not is_valid_content_sha256(legacy_digest):
                legacy_context.pop("content_sha256", None)
            context = normalize_message_context(legacy_context)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    routing_ticket = str(args.get("routing_ticket") or "").strip()
    if routing_ticket.startswith(TICKET_REF_PREFIX):
        if db is None:
            raise HTTPException(
                status_code=503,
                detail="routing_ticket 短引用需要数据库会话支持，请改传完整票据",
            )
        resolved_ticket = _lookup_ticket_ref(db, routing_ticket)
        if not resolved_ticket:
            raise HTTPException(
                status_code=403,
                detail=(
                    "routing_ticket 短引用无效或已过期（ref 与票据同为 15 分钟有效）："
                    "请重新调用 ops.routing.resolve_message_target 拿到新的 ticket_ref 后"
                    "立刻 prepare，不要复用旧的 ref"
                ),
            )
        routing_ticket = resolved_ticket
    if not routing_ticket:
        raise HTTPException(
            status_code=400,
            detail=(
                "routing_ticket is required（可直接传 resolve 返回的 ticket_ref 短引用，"
                "形如 ref:xxxxxxxx）"
            ),
        )

    # 缺 content_sha256（或占位值）时从签名票据 payload 反填：摘要来自服务端
    # 签发的票据（比信任调用方传值更安全），票据校验随后仍按完整上下文硬比对。
    # 非法摘要（路径/文件名误传）已在构造前剔除，同样落到这里走反填。
    if is_unbound_content_sha256(context.content_sha256):
        ticket_payload = _decode_ticket_payload(routing_ticket)
        ticket_context = (ticket_payload or {}).get("message_context") or {}
        bound_digest = str(ticket_context.get("content_sha256") or "").strip()
        if not bound_digest or is_unbound_content_sha256(bound_digest):
            raise HTTPException(
                status_code=400,
                detail="message_context missing content_sha256 and routing ticket "
                "does not carry a bound digest; call ops.routing.resolve_message_target "
                "first and pass its returned message_context",
            )
        context = MessageContext(
            channel=context.channel,
            channel_account_id=context.channel_account_id,
            conversation_id=context.conversation_id,
            message_id=context.message_id,
            sender_id=context.sender_id,
            content_sha256=bound_digest,
        )

    try:
        revision = compute_routing_revision(_routing_systems())
        # revision 仅作信息返回（routing_config_revision），不再作为票据有效性的
        # 硬校验条件：它是全局配置快照，任何系统路由字段变更都会使其改变，硬比对
        # 会让在途票据在配置变动时集体失效。房间作用域与审批人仍按当前配置重新校验。
        expected_service_name = args.get("service_name")
        if not expected_service_name:
            # 调用方未显式传服务名时，读取票据自身绑定的服务名作为期望值：
            # 服务级 ticket（如 crypto-trader-web）必须能被 prepare_plan 接受，
            # 而不是与 None 硬比较失败。（_decode_ticket_payload 已模块级导入）
            ticket_payload = _decode_ticket_payload(routing_ticket)
            if isinstance(ticket_payload, dict) and ticket_payload.get("service_name"):
                expected_service_name = ticket_payload.get("service_name")
        valid = verify_ticket(
            routing_ticket,
            expected_message_context=context,
            expected_system_name=args["system_name"],
            expected_service_name=expected_service_name,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=403,
            detail=f"Current routing configuration is invalid: {exc}",
        ) from exc
    if not valid:
        raise HTTPException(
            status_code=403,
            detail=(
                "Routing ticket is invalid, expired, or bound to another message target"
                "（" + _ticket_failure_reason(
                    routing_ticket, context, args["system_name"], expected_service_name
                ) + "）"
            ),
        )

    _enforce_system_room(context, args["system_name"])

    ticket_digest = hashlib.sha256(routing_ticket.encode("utf-8")).hexdigest()
    return context, revision, ticket_digest


def _freeze_file_upload_parameters(raw_parameters: dict, db, *, require_package_name: bool = False):
    raw_parameters = dict(raw_parameters or {})
    if require_package_name and not raw_parameters.get("package_name"):
        raise HTTPException(
            status_code=400,
            detail="FILE_UPLOAD steps in a batch plan must reference an OPS File Center package_name",
        )

    source, filename = _resolve_source(raw_parameters)
    remote_path = _remote_file_path(raw_parameters.get("remote_path"))
    overwrite = bool(raw_parameters.get("overwrite", False))
    confirm_path = str(raw_parameters.get("confirm_path") or "")
    if overwrite and confirm_path != remote_path:
        raise HTTPException(status_code=400, detail="Overwriting requires confirm_path equal to remote_path")

    policy = get_package_retention_policy(db) if db is not None else None
    inspection = inspect_package_file(source, filename=filename, policy=policy, calculate_sha256=True)
    if inspection.get("blockers"):
        raise HTTPException(status_code=400, detail="; ".join(inspection["blockers"]))
    package_sha256 = str(inspection.get("sha256") or "").lower()
    package_size_bytes = int(inspection.get("size_bytes") or source.stat().st_size)
    supplied_sha256 = str(raw_parameters.get("expected_sha256") or "").strip().lower()
    if supplied_sha256 and supplied_sha256 != package_sha256:
        raise HTTPException(status_code=409, detail="expected_sha256 does not match the local package")
    if raw_parameters.get("expected_size_bytes") is not None:
        try:
            supplied_size = int(raw_parameters["expected_size_bytes"])
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="expected_size_bytes must be an integer")
        if supplied_size != package_size_bytes:
            raise HTTPException(status_code=409, detail="expected_size_bytes does not match the local package")

    action_parameters = {
        "remote_path": remote_path,
        "overwrite": overwrite,
        "expected_sha256": package_sha256,
        "expected_size_bytes": package_size_bytes,
    }
    if raw_parameters.get("package_name"):
        action_parameters["package_name"] = filename
    else:
        action_parameters["local_path"] = str(source)
    if raw_parameters.get("filename") or not raw_parameters.get("package_name"):
        action_parameters["filename"] = filename
    if confirm_path:
        action_parameters["confirm_path"] = confirm_path
    return action_parameters, filename, package_sha256, package_size_bytes, remote_path


def _steps_fed_by_matrix_pull(steps: list[dict]) -> set[str]:
    """返回依赖链上存在 MATRIX_PULL 步骤的 step_key 集合。

    这些步骤的包来自审批后才执行的 MATRIX_PULL 入库，创建计划时包尚不存在，
    不能冻结其 SHA256/大小，需延迟到执行时从前置步骤结果回填。
    """
    matrix_keys = {
        step.get("step_key")
        for step in steps
        if str(step.get("action_type") or "").strip() == "MATRIX_PULL"
    }
    fed: set[str] = set()
    changed = True
    while changed:
        changed = False
        for step in steps:
            key = step.get("step_key")
            if key in fed:
                continue
            deps = [d for d in (step.get("dependencies") or [])]
            if any(d in matrix_keys or d in fed for d in deps):
                fed.add(key)
                changed = True
    return fed


def _defer_matrix_pull_fed_upload(raw_parameters: dict) -> dict:
    """为依赖 MATRIX_PULL 的 FILE_UPLOAD 步骤做仅静态字段冻结。

    包名、SHA256、大小在审批执行后由 MATRIX_PULL 结果回填，这里只校验并保留
    远端路径等与包无关的静态字段，标记 defer_package_from_dependency 供执行器识别。
    调用方已确保 package_name 缺省或与 pull 目标 filename 一致；一致的包名
    保留下来供审批展示，执行时仍以 MATRIX_PULL 实际拉取结果回填为准。
    """
    remote_path = _remote_file_path(raw_parameters.get("remote_path"))
    overwrite = bool(raw_parameters.get("overwrite", False))
    confirm_path = str(raw_parameters.get("confirm_path") or "")
    if overwrite and confirm_path != remote_path:
        raise HTTPException(
            status_code=400, detail="Overwriting requires confirm_path equal to remote_path"
        )
    deferred = {
        "remote_path": remote_path,
        "overwrite": overwrite,
        "defer_package_from_dependency": True,
    }
    supplied_name = str(raw_parameters.get("package_name") or "").strip()
    if supplied_name:
        deferred["package_name"] = supplied_name
    if confirm_path:
        deferred["confirm_path"] = confirm_path
    return deferred


# 需要步骤级 targets 的动作类型：执行器按"顶层 → action_parameters → 计划级"读，
# 建单期必须把同一口径固化到冻结的计划里（2026-11-16 FILE_UPLOAD 空目标事故）。
_TARGETS_STEP_TYPES = {
    "FILE_UPLOAD",
    "SERVICE_CONTROL",
    "HEALTH_CHECK",
    "RELEASE",
    "ROLLBACK",
    "DML",
    "TLS_MITIGATE",
    "KERNEL_INSTALL",
    "HOST_REBOOT",
    "KERNEL_VERIFY",
    "KERNEL_ROLLBACK",
    "MITIGATION_REMOVE",
    "KERNEL_EXCEPTION",
}


def _has_value(value) -> bool:
    """非空判断：None / 空串 / 空列表都算缺失。"""
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, set)):
        return any(str(item or "").strip() for item in value)
    return True


def _as_target_list(value) -> list[str]:
    """把 targets 规范成干净字符串列表（单值字符串也接受）。"""
    items = value if isinstance(value, (list, tuple, set)) else [value]
    return [str(item).strip() for item in items if str(item or "").strip()]


_TARGETS_REQUIRED_LABELS = {
    "FILE_UPLOAD": "文件上传",
    "SERVICE_CONTROL": "服务控制",
    "HEALTH_CHECK": "健康检查",
    "RELEASE": "发布",
    "ROLLBACK": "回滚",
    "DML": "数据变更",
    "TLS_MITIGATE": "TLS缓解",
    "KERNEL_INSTALL": "内核安装",
    "HOST_REBOOT": "主机重启",
    "KERNEL_VERIFY": "内核验证",
    "KERNEL_ROLLBACK": "内核回滚",
    "MITIGATION_REMOVE": "移除TLS缓解",
    "KERNEL_EXCEPTION": "内核例外登记",
}


def _require_step_targets(steps: list[dict], plan_targets, message_context=None) -> None:
    """建单期闸门：需要目标服务器的步骤必须能解析出非空 targets，否则拒绝建单。

    normalize 阶段只做"给了就上提"，如果三处都没给，计划会以 targets=[] 建单成功，
    直到执行期才炸（2026-11-16 探针 6a2c739b：FILE_UPLOAD 无 targets 仍能建单，
    拉取附件先成功、上传才失败，房间只看到 PARTIAL_FAILED）。这里把缺陷前移到建单期，
    错误信息直接告诉 agent 怎么补，避免半执行状态。
    """
    plan_list = _as_target_list(plan_targets) if _has_value(plan_targets) else []
    offenders: list[str] = []
    for step in steps:
        if not isinstance(step, dict):
            continue
        action_type = str(step.get("action_type") or "").strip()
        if action_type not in _TARGETS_STEP_TYPES:
            continue
        parameters = step.get("parameters") or {}
        action_parameters = parameters.get("action_parameters") or {}
        value = parameters.get("targets")
        if not _has_value(value):
            value = action_parameters.get("targets")
        if not _has_value(value) and plan_list:
            value = plan_list
        if not _has_value(value):
            key = str(step.get("step_key") or action_type).strip() or action_type
            offenders.append(f"{key}({action_type} {_TARGETS_REQUIRED_LABELS.get(action_type, action_type)})")
    if offenders:
        raise HTTPException(
            status_code=400,
            detail=(
                "以下步骤没有目标服务器，已拒绝建单："
                + "、".join(offenders)
                + "。targets 必须写在步骤 parameters 顶层（不要只写在 action_parameters 里），"
                "或在计划级 targets 给出；传服务器名即可，先用 ops.list_servers 或 facts 确认名称。"
            ),
        )


def _normalize_matrix_pull_steps(steps: list[dict], message_context, args: dict | None = None) -> list[dict]:
    """计划步骤参数规范化（2026-09-01，两级）。

    agent 常按步骤惯例把业务参数嵌在 action_parameters 里（实测
    plan 5e8f3551 的 MATRIX_PULL room_id/sender 与 plan fab55b7a 的
    SERVICE_CONTROL system_name/service_name 均因嵌套而执行失败，
    执行器历史版本只从顶层读取）。这里在计划创建时统一处理：

    - MATRIX_PULL：参数提升到顶层 + 用计划请求上下文补全 room_id/sender
      ——它的语义就是"拉取触发本次工单的那条消息的附件"
    - SERVICE_CONTROL：system_name/service_name 补全（顶层 args →
      action_parameters → 计划级 args），让系统级计划（service=None）
      的服务控制在创建时就有明确服务名，而不是执行时才炸
    - 其余需要 targets 的动作（FILE_UPLOAD/HEALTH_CHECK/RELEASE/
      ROLLBACK/DML）：targets 一律提升到步骤顶层（2026-11-16 事故：
      FILE_UPLOAD 只把 targets 写在 action_parameters 里，计划级又为空，
      审批回执显示"目标：无"，执行到上传步骤才抛错）
    """
    normalized = []
    for raw_step in steps:
        step = dict(raw_step)
        action_type = str(step.get("action_type") or "").strip()
        if action_type == "MATRIX_PULL":
            parameters = dict(step.get("parameters") or {})
            action_parameters = dict(parameters.get("action_parameters") or {})
            merged = {**action_parameters, **{k: v for k, v in parameters.items() if k != "action_parameters"}}
            if not str(merged.get("room_id") or "").strip():
                merged["room_id"] = message_context.conversation_id
            if not str(merged.get("sender") or "").strip():
                merged["sender"] = message_context.sender_id
            parameters = {k: v for k, v in merged.items() if k != "action_parameters"}
            step["parameters"] = parameters
        elif action_type == "SERVICE_CONTROL":
            parameters = dict(step.get("parameters") or {})
            action_parameters = dict(parameters.get("action_parameters") or {})
            plan_level = args or {}
            for key, aliases in (
                ("system_name", ("system",)),
                ("service_name", ("service",)),
                ("environment", ()),
                ("targets", ()),
            ):
                value = parameters.get(key)
                if value is None or (isinstance(value, str) and not value.strip()):
                    value = action_parameters.get(key)
                for alias in aliases:
                    if value is None or (isinstance(value, str) and not value.strip()):
                        value = parameters.get(alias) or action_parameters.get(alias)
                if (value is None or (isinstance(value, str) and not value.strip())) and plan_level.get(key):
                    value = plan_level[key]
                if value is not None and not (isinstance(value, str) and not value.strip()):
                    parameters[key] = value
            step["parameters"] = parameters
        elif action_type in _TARGETS_STEP_TYPES:
            # 2026-11-16 事故（plan e4a46a04d9e0…）：FILE_UPLOAD 的 targets 只写在
            # action_parameters，计划级 targets 为空 → 拉取成功后上传步骤直接抛
            # "文件上传操作需要至少一个目标服务器"。这里在建单期就把 targets 提升到
            # 步骤顶层（顶层 → action_parameters → 计划级 args），让冻结的计划自洽。
            parameters = dict(step.get("parameters") or {})
            action_parameters = dict(parameters.get("action_parameters") or {})
            value = parameters.get("targets")
            if not _has_value(value):
                value = action_parameters.get("targets")
            if not _has_value(value):
                value = (args or {}).get("targets")
            if _has_value(value):
                parameters["targets"] = _as_target_list(value)
            step["parameters"] = parameters
        normalized.append(step)
    return normalized


def _freeze_file_upload_plan_steps(steps: list[dict], db) -> list[dict]:
    """冻结计划中的 FILE_UPLOAD 步骤参数。

    pull-fed 步骤（依赖链上存在 MATRIX_PULL）一律走延迟冻结：包内容在
    审批执行后才由 MATRIX_PULL 拉取入库，创建时按包名查询文件中心会
    冻结到“创建时刻的旧包”——执行时 pull 结果覆盖同名包后，冻结的
    expected_sha256 必然与实际内容不符，导致 409（2026-09-09 Jun
    发版事故 plan ea7f8178 的根因）。因此：

    - 依赖 MATRIX_PULL 的 FILE_UPLOAD：只冻结静态字段（remote_path/
      overwrite/confirm_path），包名与校验和执行时从依赖结果回填；
      显式传入的 expected_sha256/expected_size_bytes 一律拒绝——
      它们无法与“执行时才知道的包”对账，保留只会复现事故。
    - 显式 package_name 与 pull 目标 filename 不一致时同样拒绝：
      混用“拉取的新包”与“文件中心旧包”语义矛盾。
    - 不依赖 MATRIX_PULL 的 FILE_UPLOAD：维持原契约，必须引用文件
      中心已存在包并冻结其校验和。
    """
    fed_by_matrix = _steps_fed_by_matrix_pull(steps)
    frozen_steps = []
    pull_filenames = {
        str((step.get("parameters") or {}).get("filename") or "").strip()
        for step in steps
        if str(step.get("action_type") or "").strip() == "MATRIX_PULL"
    }
    pull_filenames.discard("")
    for raw_step in steps:
        step = dict(raw_step)
        if str(step.get("action_type") or "").strip() == "FILE_UPLOAD":
            parameters = dict(step.get("parameters") or {})
            action_parameters = dict(parameters.get("action_parameters") or {})
            if step.get("step_key") in fed_by_matrix:
                if action_parameters.get("expected_sha256") or action_parameters.get("expected_size_bytes"):
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "FILE_UPLOAD 步骤依赖 MATRIX_PULL 时不能携带 expected_sha256/"
                            "expected_size_bytes——包在审批执行后才拉取入库，创建时无法预知"
                            "其校验和；请移除该字段，执行时将从拉取结果回填"
                        ),
                    )
                supplied_name = str(action_parameters.get("package_name") or "").strip()
                if supplied_name and pull_filenames and supplied_name not in pull_filenames:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            f"FILE_UPLOAD 步骤依赖 MATRIX_PULL，但 package_name={supplied_name!r} "
                            f"与 MATRIX_PULL 拉取目标 {sorted(pull_filenames)} 不一致；"
                            "该步骤应上传 pull 拉取的包，请对齐包名或移除 package_name 由执行时回填"
                        ),
                    )
                parameters["action_parameters"] = _defer_matrix_pull_fed_upload(action_parameters)
            else:
                action_parameters, _, _, _, _ = _freeze_file_upload_parameters(
                    action_parameters,
                    db,
                    require_package_name=True,
                )
                parameters["action_parameters"] = action_parameters
            step["parameters"] = parameters
        frozen_steps.append(step)
    return frozen_steps


# ──────────────────────────────────────────────────────────────
# ops.approval.prepare_service_control — 服务控制审批
# ──────────────────────────────────────────────────────────────

@registry.register(
    name="ops.approval.prepare_service_control",
    title="准备服务控制审批",
    description="为服务控制操作（重启/停止/启动/更新）创建不可变审批工单，返回一次性确认短语与固定格式回执 reply_template。Agent 应把 reply_template 原样发送到房间（中文 Markdown + 可复制审批行「批准 <短语>」），不要自由改写。",
    scopes=["ops:read"],
    risk="low",
    category="approval_prepare",
    input_schema={
        "type": "object",
        "properties": {
            **_common_prepare_schema()["properties"],
            "control_action": {
                "type": "string",
                "enum": ["restart", "stop", "start", "update"],
                "description": "控制操作类型：restart / stop / start / update（update=拉取镜像并重新部署）",
            },
            "targets": {
                "type": "array",
                "items": {"type": "string"},
                "description": "目标服务器列表",
            },
            "action_parameters": {
                "type": "object",
                "description": "额外参数（如 compose_service 指定 Docker Compose 服务名、命令覆盖等）",
            },
        },
        "required": _common_prepare_schema()["required"] + ["control_action", "targets"],
        "additionalProperties": False,
    },
)
def approval_prepare_service_control(args, ctx, db):
    message_context, routing_revision, ticket_digest = _validated_prepare_ticket(
        args, ctx, db
    )
    control_action = args["control_action"]
    action_label = {"restart": "重启", "stop": "停止", "start": "启动", "update": "更新"}.get(control_action, control_action)
    approvers = _lookup_approvers(
        ctx,
        args["system_name"],
        args.get("service_name"),
        channel=message_context.channel,
        channel_account_id=message_context.channel_account_id,
    )
    service = ActionApprovalService(db)
    approval, short_code = service.prepare(
        action_type="SERVICE_CONTROL",
        tool_name="ops.approval.prepare_service_control",
        message_context=message_context,
        system_name=args["system_name"],
        service_name=args.get("service_name"),
        environment=args["environment"],
        targets=args["targets"],
        action_parameters={
            "control_action": control_action,
            **args.get("action_parameters", {}),
        },
        routing_config_revision=routing_revision,
        routing_ticket_digest=ticket_digest,
        risk_level="high",
        ai_reason=args.get("ai_reason", ""),
        authorized_identities=[
            {"channel": message_context.channel, "channel_account_id": message_context.channel_account_id, "sender_id": sender_id}
            for sender_id in approvers
        ],
    )
    # 幂等复用既有 PENDING 工单时补齐短语（服务层复用分支返回空串）
    short_code = _reuse_short_code(
        short_code,
        action_types=["SERVICE_CONTROL"],
        system_name=args["system_name"],
        environment=args["environment"],
        digest=approval.action_digest,
    )
    reply_template = _approval_reply_template(
        kind="action",
        status=approval.status,
        object_id=approval.id,
        short_code=short_code,
        system_name=args["system_name"],
        service_name=args.get("service_name") or "",
        environment=args["environment"],
        targets=args["targets"],
        expires_at=approval.expires_at,
        steps=[{"action_type": "SERVICE_CONTROL"}],
        approvers=approvers,
        prod_confirm_text=_prod_confirm_clause(db, args["environment"]),
    )
    return {
        "approval_id": approval.id,
        "short_code": short_code,
        "prod_confirm_text": _prod_confirm_clause(db, args["environment"]) or None,
        "action_digest": approval.action_digest,
        "expires_at": approval.expires_at.isoformat() if approval.expires_at else None,
        "status": approval.status,
        "control_action": control_action,
        "action_label": action_label,
        "targets": args["targets"],
        "authorized_approvers": approvers,
        # 2026-10-19：审批人裸 Matrix ID 列表。Agent 发送回执时应作为 m.mentions.user_ids
        # 传下去（message 工具不支持 mentions 时保留回执里的 matrix.to 链接，同样能触发通知）。
        "reply_mentions": [_matrix_id_of(_a) for _a in approvers],
        # 固定格式回执模板：Agent 原样转发到房间，不要自由改写
        "reply_template": reply_template,
        "next_step": (
            "把 reply_template 原样发到房间等待审批——这是房间唯一消息，只发这一条"
            "（发出后立即结束回合，不得再补发收尾/总结/确认消息；回执里的 matrix.to 审批人"
            "链接必须原样保留；reply_mentions 是审批人 Matrix ID，若 message 工具支持 "
            "mentions 参数请一并传入）："
            "不要再补发第二条状态汇报或参数明细（目标机、命令、env 等结构化字段留给程序与 OPS 审批页）。"
            "审批人在同一房间回复「批准 <短语>」后调用 ops.approval.execute："
            "approval_id=本结果 approval_id、short_code=审批消息里的完整短语、"
            "room_id=审批消息所在房间、approver_matrix_id=审批人 Matrix ID。"
        ),
    }


# ──────────────────────────────────────────────────────────────
# EXEC_REMOTE：ad-hoc 远程命令执行审批（设计见 docs/exec-remote-approval-design.md）
# ──────────────────────────────────────────────────────────────
def _normalize_exec_targets(raw_targets, db, max_targets: int) -> list[str]:
    """把目标键（名称 / host / UUID / 短前缀）规范化为服务器名，并去重限数。"""
    if not isinstance(raw_targets, (list, tuple)):
        raise HTTPException(status_code=400, detail="targets 必须是字符串数组")
    seen: set[str] = set()
    canonical_targets: list[str] = []
    for item in raw_targets:
        wanted = str(item or "").strip()
        if not wanted or wanted in seen:
            continue
        srv = resolve_server(wanted, db=db)
        if not srv:
            raise HTTPException(status_code=404, detail=f"Server not found: {wanted}")
        name = str(srv.get("name") or wanted)
        if name in seen:
            continue
        seen.add(wanted)
        seen.add(name)
        canonical_targets.append(name)
    if not canonical_targets:
        raise HTTPException(status_code=400, detail="targets 不能为空")
    if len(canonical_targets) > int(max_targets):
        raise HTTPException(
            status_code=400,
            detail=f"目标数量 {len(canonical_targets)} 超出上限 {max_targets}",
        )
    return canonical_targets


def _canonical_kernel_targets(raw_targets, db) -> list[str]:
    """Resolve kernel targets to canonical server names without applying the exec target cap."""
    if isinstance(raw_targets, str):
        raw_targets = [raw_targets]
    if not isinstance(raw_targets, (list, tuple)):
        raise HTTPException(status_code=400, detail="targets 必须是字符串数组")
    out: list[str] = []
    for item in raw_targets:
        wanted = str(item or "").strip()
        if not wanted:
            continue
        srv = resolve_server(wanted, db=db)
        if not srv:
            raise HTTPException(status_code=404, detail=f"Server not found: {wanted}")
        name = str(srv.get("name") or wanted)
        if name not in out:
            out.append(name)
    return out


def _independent_kernel_approvers(approvers: list[str], message_context) -> list[str]:
    """Dirty Wrap kernel changes need an approver other than the requester."""
    actor_key = f"{message_context.channel}:{message_context.channel_account_id}:{message_context.sender_id}"
    independent = [
        sender_id for sender_id in approvers
        if f"{message_context.channel}:{message_context.channel_account_id}:{sender_id}" != actor_key
    ]
    if not independent:
        raise HTTPException(
            status_code=403,
            detail="内核变更必须由独立审批人批准：请求人不能是唯一审批人（禁止自批，且不支持临时自审批授权）",
        )
    return independent


def _kernel_note_lines(steps, action_type: str = "", parameters: dict | None = None) -> list[str]:
    """Approver-facing explanation for kernel remediation actions."""
    from app.services.kernel_security import CVE_ID, KERNEL_ACTION_TYPES

    lines: list[str] = []
    text_types = {
        str((s.get("action_type") if isinstance(s, dict) else getattr(s, "action_type", "")) or "").strip().upper()
        for s in (steps or [])
    }
    if action_type:
        text_types.add(str(action_type).upper())
    if not (text_types & KERNEL_ACTION_TYPES):
        return lines
    lines.append(
        f"- 内核修复（{CVE_ID}）：由专用执行器执行，**不套用通用 exec_remote 白名单**；"
        "必须由独立审批人批准，禁止临时自审批；步骤失败即停，已成功步骤不自动重试、不自动回滚。"
    )
    if action_type:
        detail = dict(parameters or {})
        summary = ", ".join(
            f"{k}={v}" for k, v in detail.items() if k not in {"targets", "cve_id"} and v not in (None, "", [], {})
        )
        lines.append(f"- 内核动作：`{str(action_type).upper()}`；冻结参数：`{summary or '（无）'}`")
    lines.append(
        "- 修复门槛：运行内核软件包版本须 ≥ Debian 修复版本（bookworm `6.1.195-1` / trixie `6.12.122-1`）；"
        "仅安装新内核（PATCHED_INSTALLED）**不算修复**，必须重启进入新内核并由 KERNEL_VERIFY 证明运行版本达标。"
    )
    lines.append(
        "- 缓解：`TLS_MITIGATE` 写入 `install tls /bin/false` 并验证生效；tls 正在被引用时不会强行卸载（等待重启）；"
        "重启不会清除内核本身的漏洞。"
    )
    lines.append(
        "- 回滚：`KERNEL_ROLLBACK` 仅使用执行前记录的旧内核启动项精确匹配 grub.cfg，找不到即阻断；"
        "回滚成功后主机仍为未修复（ROLLED_BACK_UNPATCHED）并恢复 tls 缓解，需重新排期或登记例外。"
    )
    lines.append(
        "- 例外：`KERNEL_EXCEPTION` 需 owner、补偿控制与到期时间；到期自动 EXPIRED 并重新计入需处置，例外不等于修复。"
    )
    return lines


def _freeze_kernel_plan_steps(steps: list[dict], db) -> tuple[list[dict], list[str]]:
    """Validate and freeze kernel remediation steps in an execution plan."""
    from app.services.kernel_remediation import normalize_kernel_parameters
    from app.services.kernel_security import KERNEL_ACTION_TYPES

    frozen_steps: list[dict] = []
    kernel_targets: list[str] = []
    for raw_step in steps:
        step = dict(raw_step)
        action_type = str(step.get("action_type") or "").strip().upper()
        if action_type not in KERNEL_ACTION_TYPES:
            frozen_steps.append(step)
            continue
        step["action_type"] = action_type
        parameters = dict(step.get("parameters") or {})
        nested = parameters.pop("action_parameters", None)
        if nested is not None and not isinstance(nested, dict):
            raise HTTPException(status_code=400, detail=f"{action_type} 的 action_parameters 必须是对象")
        merged = {**(nested or {}), **parameters}
        raw_targets = merged.get("targets")
        targets = _canonical_kernel_targets(raw_targets, db)
        if not targets:
            raise HTTPException(status_code=400, detail=f"内核步骤 {step.get('step_key') or action_type} 缺少目标服务器")
        merged.pop("targets", None)
        try:
            frozen = normalize_kernel_parameters(action_type, merged, targets)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"内核步骤 {step.get('step_key') or action_type} 参数不合法：{exc}")
        step["parameters"] = frozen
        for name in targets:
            if name not in kernel_targets:
                kernel_targets.append(name)
        frozen_steps.append(step)
    return frozen_steps, kernel_targets


@registry.register(
    name="ops.approval.prepare_exec",
    title="准备远程命令执行审批",
    description=(
        "为 ad-hoc 远程命令执行（装包 / 起服务 / 排障巡检等一次性运维）创建不可变审批工单。"
        "命令、目标、超时会被冻结并计算 SHA256，审批通过后由 OPS 内部执行器逐目标原样执行"
        "（不自动重试、不回滚）。默认 allowlist 模式：命令必须匹配管理员预置的白名单模板；"
        "破坏性命令（递归删除、mkfs、关机、改密等）在生产环境一律拒绝，非生产环境需显式 "
        "allow_destructive=true。返回的 reply_template 必须原样发送到房间，不要自由改写。"
        "中文：准备命令执行审批/远程命令审批/ad-hoc 执行审批/服务器装包起服务。"
    ),
    scopes=["ops:read"],
    risk="low",
    requires_human_approval=True,
    category="approval_prepare",
    input_schema={
        "type": "object",
        "properties": {
            **_common_prepare_schema()["properties"],
            "targets": {
                "type": "array",
                "items": {"type": "string"},
                "description": "目标服务器名称列表（也接受 host / UUID）",
            },
            "command": {
                "type": "string",
                "description": "要执行的 shell 命令（单行）；allowlist 模式下须匹配白名单模板",
            },
            "timeout": {
                "type": "integer",
                "description": "单机执行超时秒数，默认 120；上限由管理员设置（默认 300）",
            },
            "allow_destructive": {
                "type": "boolean",
                "description": "非生产环境显式放行破坏性命令；生产环境无效（恒拒）",
            },
        },
        "required": _common_prepare_schema()["required"] + ["targets", "command"],
        "additionalProperties": False,
    },
)
def approval_prepare_exec(args, ctx, db):
    """冻结 ad-hoc 命令执行参数，生成一次性审批工单。

    与 prepare_service_control 的关键差别：这里执行的是**调用方给定的命令文本**
    （而非由 OPS 按受控变量生成的服务控制命令），因此护栏更严：
    1. 调用前——denylist + 白名单模板 + 结构校验（exec_command_policy）；
    2. 审批时——人工短码 + 卡片逐字展示命令 + 命令 SHA256；
    3. 执行时——重跑同一套护栏并比对 SHA256（防 TOCTOU）。
    """
    # 延迟导入：避免 tool_policy ↔ tool_adapters 的模块级循环依赖
    from app.services.tool_policy import get_capability_settings

    message_context, routing_revision, ticket_digest = _validated_prepare_ticket(args, ctx, db)

    settings = get_capability_settings(db)
    guard = policy_from_settings(settings)

    environment = str(args.get("environment") or "")
    if is_prod_environment(environment) and not settings.get("exec_remote_allow_prod", True):
        raise HTTPException(
            status_code=403,
            detail="Ad-hoc remote exec is disabled for production (exec_remote_allow_prod=false)",
        )

    max_targets = int(guard["max_targets"])
    targets = _normalize_exec_targets(args.get("targets"), db, max_targets)
    command = str(args.get("command") or "")

    verdict = validate_exec_command(
        command,
        mode=guard["mode"],
        templates=guard["templates"],
        deny_patterns=guard["deny_patterns"],
        destructive_patterns=guard["destructive_patterns"],
        environment=environment,
        max_length=guard["max_length"],
        allow_multi_line=guard["allow_multi_line"],
        allow_destructive=bool(args.get("allow_destructive", False)),
        target_count=len(targets),
        max_targets=max_targets,
    )
    if not verdict["ok"]:
        raise HTTPException(
            status_code=403,
            detail=f"命令未通过安全护栏：{verdict['reason']}",
        )

    # 频控：限制同一请求者近 1 小时的 EXEC_REMOTE 提交次数（0 = 不限）
    max_per_hour = int(settings.get("exec_remote_max_per_hour") or 0)
    if max_per_hour > 0 and db is not None:
        from datetime import datetime, timedelta, timezone

        from app.db.models import AiActionApproval

        window_start = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
        recent = (
            db.query(AiActionApproval)
            .filter(
                AiActionApproval.action_type == "EXEC_REMOTE",
                AiActionApproval.request_sender_id == message_context.sender_id,
                AiActionApproval.created_at >= window_start,
            )
            .count()
        )
        if recent >= max_per_hour:
            raise HTTPException(
                status_code=429,
                detail=(
                    f"命令执行审批提交过于频繁：近 1 小时 {recent} 次，"
                    f"上限 {max_per_hour} 次（exec_remote_max_per_hour）。"
                    "请等待既有工单处理完成或联系管理员调整上限。"
                ),
            )

    max_timeout = int(settings.get("exec_remote_max_timeout_seconds") or 300)
    try:
        timeout = int(args.get("timeout") or 120)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="timeout 必须为整数秒")
    if timeout < 5:
        raise HTTPException(status_code=400, detail="timeout 不得小于 5 秒")
    if timeout > max_timeout:
        raise HTTPException(
            status_code=400,
            detail=f"timeout {timeout}s 超出上限 {max_timeout}s（exec_remote_max_timeout_seconds）",
        )

    command_sha256 = hashlib.sha256(command.encode("utf-8")).hexdigest()
    mode = str(guard["mode"])
    template_id = str(verdict.get("template_id") or "")

    approvers = _lookup_approvers(
        ctx,
        args["system_name"],
        args.get("service_name"),
        channel=message_context.channel,
        channel_account_id=message_context.channel_account_id,
    )

    action_parameters = {
        "command": command,
        "command_sha256": command_sha256,
        "timeout": timeout,
        "mode": mode,
        "template_id": template_id,
        "allow_destructive": bool(args.get("allow_destructive", False)),
        "guard_notes": list(verdict.get("notes") or []),
    }

    approval, short_code = ActionApprovalService(db).prepare(
        action_type="EXEC_REMOTE",
        tool_name="ops.approval.prepare_exec",
        message_context=message_context,
        system_name=args["system_name"],
        service_name=args.get("service_name"),
        environment=environment,
        targets=targets,
        action_parameters=action_parameters,
        routing_config_revision=routing_revision,
        routing_ticket_digest=ticket_digest,
        risk_level="high",
        ai_reason=args.get("ai_reason", ""),
        authorized_identities=[
            {
                "channel": message_context.channel,
                "channel_account_id": message_context.channel_account_id,
                "sender_id": sender_id,
            }
            for sender_id in approvers
        ],
    )

    # 幂等复用：相同 digest 命中既有 PENDING 工单时，服务层约定不重新签发短语
    # （返回空串，见 ActionApprovalService.prepare 与计划侧既有契约）。按既有
    # action_digest 复现同一短语，保证复用场景下回执卡片仍可照抄。
    short_code = _reuse_short_code(
        short_code,
        action_types=["EXEC_REMOTE"],
        system_name=args["system_name"],
        environment=environment,
        digest=approval.action_digest,
    )

    reply_template = _approval_reply_template(
        kind="action",
        status=approval.status,
        object_id=approval.id,
        short_code=short_code,
        system_name=args["system_name"],
        service_name=args.get("service_name") or "",
        environment=environment,
        targets=targets,
        expires_at=approval.expires_at,
        steps=[{"action_type": "EXEC_REMOTE"}],
        approvers=approvers,
        command_block=command,
        command_sha256=command_sha256,
        exec_mode=mode,
        exec_template_id=template_id,
        exec_timeout_seconds=timeout,
        risk_notes=list(verdict.get("notes") or []),
        prod_confirm_text=_prod_confirm_clause(db, environment),
    )
    return {
        "approval_id": approval.id,
        "short_code": short_code,
        "prod_confirm_text": _prod_confirm_clause(db, environment) or None,
        "action_digest": approval.action_digest,
        "expires_at": approval.expires_at.isoformat() if approval.expires_at else None,
        "status": approval.status,
        "targets": targets,
        "command": command,
        "command_sha256": command_sha256,
        "timeout": timeout,
        "mode": mode,
        "template_id": template_id,
        "authorized_approvers": approvers,
        # 2026-10-19：审批人裸 Matrix ID 列表。Agent 发送回执时应作为 m.mentions.user_ids
        # 传下去（message 工具不支持 mentions 时保留回执里的 matrix.to 链接，同样能触发通知）。
        "reply_mentions": [_matrix_id_of(_a) for _a in approvers],
        # 固定格式回执模板：Agent 原样转发到房间，不要自由改写
        "reply_template": reply_template,
        "next_step": (
            "把 reply_template 原样发到房间等待审批——这是房间唯一消息，只发这一条"
            "（发出后立即结束回合，不得再补发收尾/总结/确认消息；回执里的 matrix.to 审批人"
            "链接必须原样保留；reply_mentions 是审批人 Matrix ID，若 message 工具支持 "
            "mentions 参数请一并传入）："
            "不要再补发第二条状态汇报或参数明细（命令逐字块、SHA256、目标机等结构化字段"
            "留给程序与 OPS 审批页）。审批人在同一房间回复「批准 <短语>」"
            + ("（生产环境还要在同一条消息里带上 prod_confirm_text 从句）" if _prod_confirm_clause(db, environment) else "")
            + "后调用 ops.approval.execute：approval_id=本结果 approval_id、"
            "short_code=审批消息里的完整短语、room_id=审批消息所在房间、"
            "approver_matrix_id=审批人 Matrix ID。"
        ),
    }


@registry.register(
    name="ops.approval.prepare_kernel_action",
    title="准备内核修复动作审批",
    description=(
        "为 Dirty Wrap（CVE-2026-145930）内核修复创建不可变审批工单。动作类型："
        "TLS_MITIGATE（写 install tls /bin/false 并验证，不强行卸载在用 tls）、"
        "KERNEL_INSTALL（仅允许 linux-image/headers-amd64|cloud-amd64，apt candidate 必须 ≥ Debian 修复门槛，"
        "只安装不重启，PATCHED_INSTALLED 不算修复）、HOST_REBOOT（仅单机，仅当已装达标内核）、"
        "KERNEL_VERIFY（验证运行内核软件包版本 ≥ 修复门槛、可选要求缓解生效与旧内核）、"
        "KERNEL_ROLLBACK（仅单机，按记录的旧启动项精确匹配，回滚后仍为未修复并恢复缓解）、"
        "MITIGATION_REMOVE（仅运行内核已达修复门槛后移除 dirtywrap.conf 中的 tls 安装拦截行）、"
        "KERNEL_EXCEPTION（仅单机，需 owner、compensating_control、reason、due_at，到期自动失效）。"
        "HOST_REBOOT/KERNEL_ROLLBACK 必须提供 drain_confirmed_by（确认已摘流的责任人）；"
        "安装前预检磁盘、apt 锁、DKMS；重启前后按 systemd/docker/pm2 做业务健康门禁；"
        "内核动作受每主机互斥锁与可选维护窗口（not_before/not_after，≤12h）约束。"
        "参数在建单时校验冻结；必须由独立审批人（非请求人）批准，禁止临时自审批。"
        "返回 reply_template 必须原样发送到房间，审批通过后调用 ops.approval.execute 执行。"
        "中文：内核修复审批/Dirty Wrap 修复/TLS 缓解/内核升级/内核回滚/内核验证/内核例外。"
    ),
    scopes=["ops:read"],
    risk="low",
    requires_human_approval=True,
    category="approval_prepare",
    keywords=["内核修复", "Dirty Wrap", "CVE-2026-145930", "kernel", "TLS_MITIGATE", "KERNEL_INSTALL", "KERNEL_VERIFY", "KERNEL_ROLLBACK"],
    input_schema={
        "type": "object",
        "properties": {
            **_common_prepare_schema()["properties"],
            "targets": {
                "type": "array",
                "items": {"type": "string"},
                "description": "目标服务器名称列表（也接受 host / UUID）",
            },
            "action_type": {
                "type": "string",
                "enum": ["TLS_MITIGATE", "KERNEL_INSTALL", "HOST_REBOOT", "KERNEL_VERIFY", "KERNEL_ROLLBACK", "MITIGATION_REMOVE", "KERNEL_EXCEPTION"],
                "description": "内核修复动作类型",
            },
            "parameters": {
                "type": "object",
                "description": (
                    "动作参数：TLS_MITIGATE {unload_if_unused?: bool, not_before?, not_after?}；KERNEL_INSTALL {packages?: "
                    "[linux-image-amd64|linux-headers-amd64|linux-image-cloud-amd64|linux-headers-cloud-amd64], allow_dkms_rebuild?: bool, "
                    "not_before?, not_after?}；"
                    "HOST_REBOOT {reboot_timeout_seconds?: 60..1800, drain_confirmed_by: string（必填，已摘流责任人）, "
                    "not_before?, not_after?}；KERNEL_VERIFY {require_mitigation?: bool, old_kernel?: string}；"
                    "KERNEL_ROLLBACK {reboot_timeout_seconds?: int, old_kernel?: string, drain_confirmed_by: string（必填）, not_before?, not_after?}；"
                    "MITIGATION_REMOVE {not_before?, not_after?}（仅运行内核已修复）；KERNEL_EXCEPTION {owner, "
                    "compensating_control, reason, due_at ISO-8601（未来且≤180天）}。"
                ),
            },
        },
        "required": _common_prepare_schema()["required"] + ["targets", "action_type"],
        "additionalProperties": False,
    },
)
def approval_prepare_kernel_action(args, ctx, db):
    """Freeze a kernel remediation action and create an independent-approval ticket."""
    from app.services.kernel_remediation import normalize_kernel_parameters
    from app.services.kernel_security import CVE_ID

    message_context, routing_revision, ticket_digest = _validated_prepare_ticket(args, ctx, db)
    environment = str(args.get("environment") or "")
    action_type = str(args.get("action_type") or "").strip().upper()
    targets = _canonical_kernel_targets(args.get("targets"), db)
    if not targets:
        raise HTTPException(status_code=400, detail="targets 不能为空")
    parameters = args.get("parameters") or {}
    if not isinstance(parameters, dict):
        raise HTTPException(status_code=400, detail="parameters 必须是对象")
    try:
        frozen = normalize_kernel_parameters(action_type, parameters, targets)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"内核动作参数不合法：{exc}")

    # 环境隔离：目标必须属于 system@environment 的权威服务器清单（与计划同一闸门口径）。
    from app.services.execution_plan import validate_targets_in_environment
    from app.services.execution_plan import EnvironmentTargetViolation
    try:
        validate_targets_in_environment(db, args["system_name"], environment, targets, phase="prepare")
    except EnvironmentTargetViolation as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    approvers = _independent_kernel_approvers(
        _lookup_approvers(
            ctx,
            args["system_name"],
            args.get("service_name"),
            channel=message_context.channel,
            channel_account_id=message_context.channel_account_id,
        ),
        message_context,
    )
    approval, short_code = ActionApprovalService(db).prepare(
        action_type=action_type,
        tool_name="ops.approval.prepare_kernel_action",
        message_context=message_context,
        system_name=args["system_name"],
        service_name=args.get("service_name"),
        environment=environment,
        targets=targets,
        action_parameters=frozen,
        routing_config_revision=routing_revision,
        routing_ticket_digest=ticket_digest,
        risk_level="high",
        ai_reason=args.get("ai_reason", ""),
        authorized_identities=[
            {
                "channel": message_context.channel,
                "channel_account_id": message_context.channel_account_id,
                "sender_id": sender_id,
            }
            for sender_id in approvers
        ],
    )
    short_code = _reuse_short_code(
        short_code,
        action_types=[action_type],
        system_name=args["system_name"],
        environment=environment,
        digest=approval.action_digest,
    )
    prod_confirm_text = _prod_confirm_clause(db, environment)
    reply_template = _approval_reply_template(
        kind="action",
        status=approval.status,
        object_id=approval.id,
        short_code=short_code,
        system_name=args["system_name"],
        service_name=args.get("service_name") or "",
        environment=environment,
        targets=targets,
        expires_at=approval.expires_at,
        steps=[{"action_type": action_type}],
        approvers=approvers,
        prod_confirm_text=prod_confirm_text,
        extra_note_lines=_kernel_note_lines([], action_type=action_type, parameters=frozen),
    )
    return {
        "approval_id": approval.id,
        "short_code": short_code,
        "prod_confirm_text": prod_confirm_text or None,
        "action_digest": approval.action_digest,
        "expires_at": approval.expires_at.isoformat() if approval.expires_at else None,
        "status": approval.status,
        "action_type": action_type,
        "cve_id": CVE_ID,
        "targets": targets,
        "parameters": {k: v for k, v in frozen.items() if k != "targets"},
        "authorized_approvers": approvers,
        "reply_mentions": [_matrix_id_of(_a) for _a in approvers],
        "reply_template": reply_template,
        "next_step": (
            "把 reply_template 原样发到房间等待独立审批人批准（不要补发第二条说明）；"
            "审批人在同一房间回复「批准 <确认短语>」"
            + ("（生产环境还需带上 prod_confirm_text 从句）" if prod_confirm_text else "")
            + "后调用 ops.approval.execute：approval_id=本结果 approval_id、short_code=审批消息里的完整短语、"
            "room_id=审批消息所在房间、approver_matrix_id=审批人 Matrix ID。"
            "升级/重启/回滚逐台推进，每台重启后调用 KERNEL_VERIFY 确认运行内核版本达标（PATCHED_INSTALLED 不算修复）。"
        ),
    }


@registry.register(
    name="ops.approval.prepare_file_upload",
    title="Prepare file upload approval",
    description=(
        "Create a one-time Element approval for uploading a validated package to one or more "
        "configured servers. The package checksum, size, targets, and remote path are frozen "
        "in the approval; approval execution performs the SFTP upload only."
    ),
    scopes=["ops:read"],
    risk="low",
    category="approval_prepare",
    input_schema={
        "type": "object",
        "properties": {
            **_common_prepare_schema()["properties"],
            "targets": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Configured target server names",
            },
            "action_parameters": {
                "type": "object",
                "properties": {
                    "package_name": {"type": "string"},
                    "local_path": {"type": "string"},
                    "filename": {"type": "string"},
                    "remote_path": {"type": "string"},
                    "overwrite": {"type": "boolean", "default": False},
                    "confirm_path": {"type": "string"},
                    "expected_sha256": {"type": "string"},
                    "expected_size_bytes": {"type": "integer"},
                },
                "required": ["remote_path"],
                "additionalProperties": False,
            },
        },
        "required": _common_prepare_schema()["required"] + ["targets", "action_parameters"],
        "additionalProperties": False,
    },
)
def approval_prepare_file_upload(args, ctx, db):
    message_context, routing_revision, ticket_digest = _validated_prepare_ticket(
        args, ctx, db
    )

    targets = [str(item or "").strip() for item in (args.get("targets") or [])]
    if not targets or any(not item for item in targets):
        raise HTTPException(status_code=400, detail="File upload approval requires at least one target server")
    if len(set(targets)) != len(targets):
        raise HTTPException(status_code=400, detail="Duplicate target servers are not allowed")

    action_parameters, filename, package_sha256, package_size_bytes, remote_path = _freeze_file_upload_parameters(
        args.get("action_parameters") or {},
        db,
    )

    approvers = _lookup_approvers(
        ctx,
        args["system_name"],
        args.get("service_name"),
        channel=message_context.channel,
        channel_account_id=message_context.channel_account_id,
    )
    service = ActionApprovalService(db)
    approval, short_code = service.prepare(
        action_type="FILE_UPLOAD",
        tool_name="ops.approval.prepare_file_upload",
        message_context=message_context,
        system_name=args["system_name"],
        service_name=args.get("service_name"),
        environment=args["environment"],
        targets=targets,
        action_parameters=action_parameters,
        routing_config_revision=routing_revision,
        routing_ticket_digest=ticket_digest,
        risk_level="high",
        ai_reason=args.get("ai_reason", ""),
        package_name=filename,
        package_sha256=package_sha256,
        package_size_bytes=package_size_bytes,
        authorized_identities=[
            {"channel": message_context.channel, "channel_account_id": message_context.channel_account_id, "sender_id": sender_id}
            for sender_id in approvers
        ],
    )
    # 幂等复用既有 PENDING 工单时补齐短语（服务层复用分支返回空串）
    short_code = _reuse_short_code(
        short_code,
        action_types=["FILE_UPLOAD"],
        system_name=args["system_name"],
        environment=args["environment"],
        digest=approval.action_digest,
    )
    return {
        "approval_id": approval.id,
        "short_code": short_code,
        "action_type": approval.action_type,
        "action_digest": approval.action_digest,
        "expires_at": approval.expires_at.isoformat() if approval.expires_at else None,
        "status": approval.status,
        "system_name": args["system_name"],
        "service_name": args.get("service_name"),
        "targets": targets,
        "package_name": filename,
        "package_size_bytes": package_size_bytes,
        "package_sha256": package_sha256,
        "remote_path": remote_path,
        "overwrite": action_parameters.get("overwrite", False),
        "authorized_approvers": approvers,
        # 2026-10-19：审批人裸 Matrix ID 列表。Agent 发送回执时应作为 m.mentions.user_ids
        # 传下去（message 工具不支持 mentions 时保留回执里的 matrix.to 链接，同样能触发通知）。
        "reply_mentions": [_matrix_id_of(_a) for _a in approvers],
    }


# ──────────────────────────────────────────────────────────────
# ops.approval.execute / reject / get — 审批操作
# ──────────────────────────────────────────────────────────────

@registry.register(
    name="ops.approval.execute",
    title="执行已审批的操作",
    description="消费审批确认短语（如「批准服务控制 crypto-trader@test A3F9C2D1」），验证通过后将审批工单标记为 EXECUTING 并触发实际操作（部署/回滚/DML/包清理）。安全门禁是确认短语本身（一次性、15 分钟过期、绑定房间+事件、内容指纹防跨单复用），而非调用方 token scope，因此只需 ops:read。生产环境（environment=prod）另有第 4 层防护 strict_prod_confirmation：除短语外还必须回传 prepare 返回的 prod_confirm_text（固定从句「我确认生产操作」），审批人也必须在同一条消息里同时给出该从句。",
    scopes=["ops:read"],
    risk="low",
    category="approval_execute",
    write=False,
    input_schema={
        "type": "object",
        "properties": {
            "approval_id": {"type": "string", "description": "审批工单 ID"},
            "short_code": {"type": "string", "description": "一次性确认短语，来自 prepare 返回（如 批准服务控制 crypto-trader@test A3F9C2D1）"},
            "prod_confirm_text": {"type": "string", "description": "生产环境额外确认从句（第 4 层）：environment 为生产时，准备阶段的回执里会给出一句固定中文（如 我确认生产操作），审批人必须在同一条消息里同时给出该从句与一次性短语。把从句原样放在这里；若审批人写成「批准 <短语> <从句>」整行，也可只把整行放进 short_code，系统会自动剥离从句。"},
            "message_context": message_context_schema(),
            "approver_matrix_id": {"type": "string", "description": "审批人的 Matrix user ID"},
            "room_id": {"type": "string", "description": "Matrix 房间 ID"},
            "approval_event_id": {"type": "string", "description": "审批消息的 Matrix 事件 ID"},
        },
        "required": ["approval_id", "short_code"],
        "additionalProperties": False,
    },
)
def approval_execute(args, ctx, db):
    # execute is called from the same room that prepared the approval, so the
    # room_id is the natural anchor for the binding check.
    approval_context = normalize_message_context(
        args.get("message_context") or {
            "room_id": args.get("room_id"),
            "request_event_id": args.get("approval_event_id"),
            "sender_matrix_id": args.get("approver_matrix_id"),
            "content_sha256": args.get("content_sha256") or "0" * 64,
        }
    )
    service = ActionApprovalService(db)
    approval = service.consume(
        approval_id=args["approval_id"],
        short_code=args["short_code"],
        approver_matrix_id=approval_context.sender_id,
        room_id=approval_context.conversation_id,
        approval_event_id=approval_context.message_id,
        approval_context=approval_context,
        prod_confirm_text=args.get("prod_confirm_text"),
    )
    if not approval:
        return {
            "ok": False,
            "error": (
                getattr(service, "last_consume_error", "")
                or "确认短语无效、已过期、已被消费或房间不匹配"
            ),
            "approval_id": args["approval_id"],
        }

    # 同步执行已审批操作。单机部署不需要异步 job 队列，consume 成功后
    # 立即在当前事务中执行，执行结果直接反映在 approval.status 上。
    from app.services.approval_executor import ApprovalExecutor
    executor = ApprovalExecutor(db)
    approval = executor.execute(approval.id)

    if not approval:
        return {
            "ok": False,
            "error": "执行器未找到审批工单",
            "approval_id": args["approval_id"],
        }

    return {
        "ok": approval.status == "SUCCEEDED",
        "approval_id": approval.id,
        "message_context": {
            "channel": approval.channel,
            "channel_account_id": approval.channel_account_id,
            "conversation_id": approval.conversation_id,
            "message_id": approval.request_message_id,
            "sender_id": approval.request_sender_id,
            "content_sha256": approval.content_sha256,
        },
        "action_type": approval.action_type,
        "status": approval.status,
        "approved_by": approval.approved_by,
        "approved_at": approval.approved_at.isoformat() if approval.approved_at else None,
        "executed_at": approval.executed_at.isoformat() if approval.executed_at else None,
        "execution_result": approval.execution_result,
        "failure_reason": approval.failure_reason,
        # 固定格式回执模板：Agent 原样发送到房间作为唯一回报——不要自行把
        # execution_result 逐目标明细 / 命令 / 环境变量另组一条消息播报。
        "reply_template": _action_reply_template(approval),
        "message": (
            f"审批已通过，操作 {approval.action_type} 执行{'成功' if approval.status == 'SUCCEEDED' else '失败'}"
            if approval.status in ("SUCCEEDED", "FAILED")
            else f"审批已通过，操作 {approval.action_type} 状态: {approval.status}"
        ),
        "next_step": (
            "把 reply_template 原样发送到房间作为唯一回报——只发这一条："
            "不要再补发第二条状态汇报或执行明细（逐目标 stdout/stderr、命令、耗时、"
            "环境变量等留在结构化字段与审计链路里，需要时看 OPS 审计页操作链路回放）。"
        ),
    }


# ──────────────────────────────────────────────────────────────
# ops.approval.list — 审批列表
# ──────────────────────────────────────────────────────────────

@registry.register(
    name="ops.approval.list",
    title="查询审批列表",
    description="查询审批工单列表，可按状态、操作类型过滤。",
    scopes=["ops:read"],
    risk="low",
    category="approval_read",
    input_schema={
        "type": "object",
        "properties": {
            "status": {"type": "string", "description": "状态过滤"},
            "action_type": {"type": "string", "description": "操作类型过滤"},
            "limit": {"type": "integer", "description": "返回数量，默认 50"},
            "message_context": message_context_schema(),
            "room_id": {
                "type": "string",
                "description": "Legacy Matrix room ID",
            },
        },
        "additionalProperties": False,
    },
)
def approval_list(args, ctx, db):
    from app.db.models import AiActionApproval

    query = db.query(AiActionApproval)
    if "message_context" in args:
        context = normalize_message_context(args["message_context"])
        query = query.filter(
            AiActionApproval.channel == context.channel,
            AiActionApproval.channel_account_id == context.channel_account_id,
            AiActionApproval.conversation_id == context.conversation_id,
        )
    elif "room_id" in args:
        context = normalize_message_context({
            "room_id": str(args.get("room_id") or "").strip(),
            "request_event_id": "approval-list",
            "sender_matrix_id": "approval-list",
            "content_sha256": "0" * 64,
        })
        query = query.filter(
            AiActionApproval.channel == context.channel,
            AiActionApproval.channel_account_id == context.channel_account_id,
            AiActionApproval.conversation_id == context.conversation_id,
        )
    if args.get("status"):
        query = query.filter(AiActionApproval.status == args["status"])
    if args.get("action_type"):
        query = query.filter(AiActionApproval.action_type == args["action_type"])
    items = query.order_by(AiActionApproval.created_at.desc()).limit(int(args.get("limit", 50))).all()

    return {
        "ok": True,
        "total": len(items),
        "items": [
            {
                "approval_id": a.id,
                "action_type": a.action_type,
                "status": a.status,
                "system_name": (a.request_payload or {}).get("system_name"),
                "environment": (a.request_payload or {}).get("environment"),
                "risk_level": a.risk_level,
                "created_at": a.created_at.isoformat() if a.created_at else None,
                "expires_at": a.expires_at.isoformat() if a.expires_at else None,
                "approved_by": a.approved_by,
                "message_context": {
                    "channel": a.channel,
                    "channel_account_id": a.channel_account_id,
                    "conversation_id": a.conversation_id,
                    "message_id": a.request_message_id,
                    "sender_id": a.request_sender_id,
                    "content_sha256": a.content_sha256,
                },
            }
            for a in items
        ],
    }


# ──────────────────────────────────────────────────────────────
# ops.approval.expire_stale — 过期清理
# ──────────────────────────────────────────────────────────────


# ──────────────────────────────────────────────────────────────
# ops.approval.prepare_plan / execute_plan — 消息级执行计划
# ──────────────────────────────────────────────────────────────
#
# 一条 Element 消息对应一个 ExecutionPlan：授权人批准一次后，计划内
# 声明的多个步骤按顺序自动执行，不再逐步骤审批。
# 注意：这些工具绝不调用旧 prepare_* 审批工具（避免审批递归）。


def _plan_steps_schema() -> dict:
    """执行计划步骤的 JSON schema（用于 prepare_plan 输入）。"""
    return {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "step_key": {"type": "string", "description": "计划内唯一步骤键"},
                "action_type": {"type": "string", "description": "Step type: SERVICE_CONTROL / FILE_UPLOAD / HEALTH_CHECK / RELEASE / ROLLBACK / DML / PACKAGE_CLEANUP / MATRIX_PULL（从 Matrix 房间拉取附件到文件中心，parameters: room_id, sender, minutes?, filename?, system?, service?, overwrite?）。注意：FILE_UPLOAD 若依赖 MATRIX_PULL（直接或间接），其包与校验和由执行时拉取结果回填——禁止携带 expected_sha256/expected_size_bytes，package_name 只能等于 MATRIX_PULL 的 filename 或省略；独立 FILE_UPLOAD 才要求 package_name 引用文件中心已存在包并冻结其校验和。内核修复（Dirty Wrap CVE-2026-145930）追加步骤类型：TLS_MITIGATE / KERNEL_INSTALL / HOST_REBOOT / KERNEL_VERIFY / KERNEL_ROLLBACK / KERNEL_EXCEPTION；每步 parameters 顶层必须给 targets（HOST_REBOOT/KERNEL_ROLLBACK/KERNEL_EXCEPTION 仅单机；KERNEL_INSTALL packages 仅允许 linux-image/headers-amd64|cloud-amd64；TLS_MITIGATE unload_if_unused 默认 true；KERNEL_EXCEPTION 需 owner/compensating_control/reason/due_at）。内核计划必须由独立审批人批准，禁止与 temporary_grant_id/grant_self_approval 同用。"},
                "parameters": {
                    "type": "object",
                    "description": (
                        "冻结的步骤参数。需要目标服务器的步骤（FILE_UPLOAD / SERVICE_CONTROL / "
                        "HEALTH_CHECK / RELEASE / ROLLBACK / DML / TLS_MITIGATE / KERNEL_INSTALL / "
                        "HOST_REBOOT / KERNEL_VERIFY / KERNEL_ROLLBACK / MITIGATION_REMOVE / KERNEL_EXCEPTION）必须把 targets 写成步骤"
                        "顶层字段 [\"服务器名\"]；只写在 action_parameters 里会被建单规范化上提，"
                        "但两者都缺失时执行期必然失败。"
                    ),
                },
                "dependencies": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "依赖的前置步骤 step_key 列表",
                },
            },
            "required": ["step_key", "action_type"],
            "additionalProperties": False,
        },
    }


@registry.register(
    name="ops.approval.prepare_plan",
    title="准备消息级执行计划审批",
    description="为一条 Element 消息的完整执行流程创建不可变执行计划，返回一次性确认短语与固定格式回执 reply_template。Agent 应把 reply_template 原样发送到房间（Matrix msgtype=m.text，中文 Markdown：计划ID/确认短语/审批人/服务/环境/目标/步骤/包大小/SHA256/有效期 + 可复制审批行「批准 <短语>」），不要自由改写、截断或重排。授权人批准一次后，计划内所有步骤按顺序自动执行。相同计划内容（plan_digest）的待审批计划幂等复用，不生成新短语。",
    scopes=["ops:read"],
    risk="low",
    category="approval_prepare",
    input_schema={
        "type": "object",
        "properties": {
            **_common_prepare_schema()["properties"],
            "targets": {
                "type": "array",
                "items": {"type": "string"},
                "description": "目标服务器列表",
            },
            "steps": _plan_steps_schema(),
            "policy": {
                "type": "object",
                "description": "执行策略（如 continue_on_error / max_retries）。含内核修复步骤的计划强制 continue_on_error=false、max_retries=0；传入 continue_on_error=true 会被拒绝（400）。",
            },
            "risk_level": {"type": "string", "description": "风险等级（low/medium/high）"},
            "temporary_grant_id": {
                "type": "string",
                "description": "临时自审批授权 ID（可选；存在时校验当前请求方为活跃受益人）",
            },
            "grant_self_approval": {
                "type": "boolean",
                "description": "请求方申请自审批路径（可选；存在活跃授权时自动附加）",
            },
        },
        "required": _common_prepare_schema()["required"] + ["steps"],
        "additionalProperties": False,
    },
)
def approval_prepare_plan(args, ctx, db):
    """创建消息级执行计划并返回一次性确认短语。

    若存在活跃临时自审批授权且当前请求方为授权受益人，则把受益人加入
    授权身份集合并记录 temporary_grant_id，使受益人可通过自审批路径消费计划。
    原始审批人始终保留在授权身份中。
    """
    from app.services.temporary_approval import TemporaryApprovalService

    message_context, routing_revision, ticket_digest = _validated_prepare_ticket(
        args, ctx, db
    )
    approvers = _lookup_approvers(
        ctx,
        args["system_name"],
        args.get("service_name"),
        channel=message_context.channel,
        channel_account_id=message_context.channel_account_id,
    )
    normalized_steps = _normalize_matrix_pull_steps(args["steps"], message_context, args)
    # 建单期硬闸门：需要目标服务器的步骤解析不出 targets 直接拒绝，
    # 不允许以 targets=[] 建单、等到执行期才炸（2026-11-16 探针 6a2c739b）。
    _require_step_targets(normalized_steps, args.get("targets"), message_context)
    steps = _freeze_file_upload_plan_steps(normalized_steps, db)
    from app.services.kernel_security import KERNEL_ACTION_TYPES

    has_kernel = any(
        isinstance(step, dict) and str(step.get("action_type") or "").strip().upper() in KERNEL_ACTION_TYPES
        for step in steps
    )
    kernel_targets: list[str] = []
    if has_kernel:
        if args.get("temporary_grant_id") or args.get("grant_self_approval"):
            raise HTTPException(
                status_code=400,
                detail="内核修复步骤必须由独立审批人批准，禁止与 temporary_grant_id / grant_self_approval 临时自审批授权同用",
            )
        approvers = _independent_kernel_approvers(approvers, message_context)
        steps, kernel_targets = _freeze_kernel_plan_steps(steps, db)
    raw_policy = args.get("policy") or {}
    if not isinstance(raw_policy, dict):
        raise HTTPException(status_code=400, detail="policy 必须是对象")
    policy = dict(raw_policy)
    if has_kernel:
        if bool(policy.get("continue_on_error", False)):
            raise HTTPException(status_code=400, detail="含内核修复步骤的执行计划强制失败即停，禁止 continue_on_error=true")
        policy["continue_on_error"] = False
        policy["max_retries"] = 0
    service = ExecutionPlanService(db)

    # 临时自审批授权：请求方为活跃授权受益人时自动附加自审批路径。
    temporary_grant_id = None
    authorized = [
        {"channel": message_context.channel, "channel_account_id": message_context.channel_account_id, "sender_id": sender_id}
        for sender_id in approvers
    ]
    grant_service = TemporaryApprovalService(db)
    action_types = [step.get("action_type") for step in steps if isinstance(step, dict)]
    if not has_kernel and grant_service.is_self_approval_allowed(
        actor_key=message_context.actor_key,
        system_name=args["system_name"],
        environment_name=args["environment"],
        action_types=action_types,
        message_context=message_context,
    ):
        active = grant_service.get_active_grant(
            actor_key=message_context.actor_key,
            system_name=args["system_name"],
            environment_name=args["environment"],
            message_context=message_context,
        )
        if active is not None:
            temporary_grant_id = active.id
            beneficiary_identity = {
                "channel": message_context.channel,
                "channel_account_id": message_context.channel_account_id,
                "sender_id": message_context.sender_id,
            }
            if beneficiary_identity not in authorized:
                authorized.append(beneficiary_identity)

    plan_targets = _canonical_kernel_targets(args.get("targets") or [], db) if has_kernel else list(args.get("targets") or [])
    for name in kernel_targets:
        if name not in plan_targets:
            plan_targets.append(name)

    plan, short_code = service.prepare(
        message_context=message_context,
        system_name=args["system_name"],
        service_name=args.get("service_name"),
        environment=args["environment"],
        targets=plan_targets,
        steps=steps,
        policy=policy,
        routing_config_revision=routing_revision,
        routing_ticket_digest=ticket_digest,
        risk_level=args.get("risk_level", "high"),
        ai_reason=args.get("ai_reason", ""),
        authorized_identities=authorized,
        temporary_grant_id=temporary_grant_id,
    )

    # 提取制品信息（FILE_UPLOAD 冻结参数；MATRIX_PULL 回填步骤无冻结值则缺省）
    package_size_bytes = None
    package_sha256 = ""
    for s in plan.steps:
        if str(s.action_type or "").strip() == "FILE_UPLOAD":
            ap = (s.parameters or {}).get("action_parameters") or {}
            if ap.get("expected_size_bytes"):
                package_size_bytes = int(ap["expected_size_bytes"])
            if ap.get("expected_sha256"):
                package_sha256 = str(ap["expected_sha256"]).lower()
            break

    # 幂等复用既有 PENDING 计划时补齐短语（ExecutionPlanService.prepare 复用分支
    # 返回空串）。action_types 必须按 step_order 还原成创建 manifest 的顺序，
    # 否则多动作计划的短语可能复现成另一种拼接结果。
    short_code = _reuse_short_code(
        short_code,
        action_types=[
            s.action_type
            for s in sorted(plan.steps, key=lambda item: getattr(item, "step_order", 0) or 0)
        ],
        system_name=plan.system_name,
        environment=plan.environment,
        digest=plan.plan_digest,
    )

    prod_confirm_text = _prod_confirm_clause(db, plan.environment)

    reply_template = _approval_reply_template(
        kind="plan",
        status=plan.status,
        object_id=plan.id,
        short_code=short_code,
        system_name=plan.system_name,
        service_name=plan.service_name,
        environment=plan.environment,
        targets=plan.targets,
        expires_at=plan.expires_at,
        steps=plan.steps,
        approvers=approvers,
        package_size_bytes=package_size_bytes,
        package_sha256=package_sha256,
        prod_confirm_text=prod_confirm_text,
        extra_note_lines=_kernel_note_lines(plan.steps) if has_kernel else None,
    )

    return {
        "plan_id": plan.id,
        "short_code": short_code,
        "plan_digest": plan.plan_digest,
        "status": plan.status,
        "expires_at": plan.expires_at.isoformat() if plan.expires_at else None,
        "system_name": plan.system_name,
        "service_name": plan.service_name,
        "environment": plan.environment,
        "targets": plan.targets,
        "package_size_bytes": package_size_bytes,
        "package_sha256": package_sha256,
        "step_count": len(plan.steps),
        "temporary_grant_id": plan.temporary_grant_id,
        "steps": [
            {
                "step_key": s.step_key,
                "step_order": s.step_order,
                "action_type": s.action_type,
                "status": s.status,
                "approval_details": step_approval_details(s.action_type, s.parameters, plan.targets),
            }
            for s in plan.steps
        ],
        "authorized_approvers": approvers,
        # 2026-10-19：审批人裸 Matrix ID 列表。Agent 发送回执时应作为 m.mentions.user_ids
        # 传下去（message 工具不支持 mentions 时保留回执里的 matrix.to 链接，同样能触发通知）。
        "reply_mentions": [_matrix_id_of(_a) for _a in approvers],
        # 生产环境额外确认从句（第 4 层 strict_prod_confirmation）：非 null 时
        # 审批人必须把这一句与确认短语写在同一条消息里，否则 execute_plan 会拒绝。
        "prod_confirm_text": prod_confirm_text or None,
        # 固定格式回执模板：Agent 应原样发送到房间（Matrix msgtype=m.text），
        # 不要自由改写/截断/重排；如需自定义展示，使用上面的结构化字段自组。
        "reply_template": reply_template,
        "next_step": (
            "把 reply_template 原样发到房间等待审批——这是房间唯一消息，只发这一条"
            "（发出后立即结束回合，不得再补发收尾/总结/确认消息；回执里的 matrix.to 审批人"
            "链接必须原样保留；reply_mentions 是审批人 Matrix ID，若 message 工具支持 "
            "mentions 参数请一并传入）："
            "不要再补发第二条状态汇报或参数明细（目标机 / env / compose_args / 步骤明细 / "
            "计划字段）——结构化字段是给程序与 OPS 执行计划详情页用的；"
            "扫描房间/读事件/核对附件等中间动作静默执行，不要把过程复述到房间。"
            "当审批人在同一房间回复"
            f"「批准 {short_code}"
            + (f" {prod_confirm_text}" if prod_confirm_text else "")
            + "」后，立即调用 ops.approval.execute_plan："
            "plan_id=本结果 plan_id、short_code=审批消息里的完整短语、"
            + (
                f"prod_confirm_text={prod_confirm_text}（本计划是生产环境，"
                "必须原样回传该从句，否则会被拒绝）、"
                if prod_confirm_text
                else ""
            )
            + "room_id=审批消息所在房间、approver_matrix_id=审批人 Matrix ID。"
            "不要因'缺少上下文'而停止——房间与审批人就是审批消息本身携带的，"
            "直接调用即可。"
            "execute_plan 默认异步（mode=async）：调用后立即拿到受理回执（job_id），"
            "把受理回执原样发到房间作为唯一消息后结束本轮——不要调用 ops.wait_job 或轮询等待；"
            "需要结果时用 ops.get_job_status(job_id) 查询，把 job.result.reply_template 原样发到房间。"
        ),
    }


def _approval_execution_result(plan) -> Dict[str, Any]:
    """执行完成后的完整结果载荷：同步返回与后台 job.result_json 共用同一份。

    状态分派（SUCCEEDED / PARTIAL_FAILED / FAILED / 其他）决定 next_step 引导，
    文字与旧同步实现保持一致，Agent 侧行为不变。
    """
    result = {
        "ok": plan.status == "SUCCEEDED",
        "completed": True,
        "plan_id": plan.id,
        "message_context": {
            "channel": plan.channel,
            "channel_account_id": plan.channel_account_id,
            "conversation_id": plan.conversation_id,
            "message_id": plan.request_message_id,
            "sender_id": plan.request_sender_id,
            "content_sha256": plan.content_sha256,
        },
        "plan_digest": plan.plan_digest,
        "status": plan.status,
        "approved_by": plan.approved_by,
        "approved_at": plan.approved_at.isoformat() if plan.approved_at else None,
        "failure_reason": plan.failure_reason,
        "steps": [
            {
                "step_key": s.step_key,
                "action_type": s.action_type,
                "status": s.status,
                "result": s.result,
                "error_message": s.error_message,
                "attempt_count": s.attempt_count,
            }
            for s in plan.steps
        ],
        # 固定格式回执模板：Agent 把它原样发送到房间作为唯一回报——
        # 不要再自行复述执行过程/步骤流水/中间轮询（会造成过程刷屏）。
        "reply_template": _execution_reply_template(plan),
        "message": (
            f"执行计划已完成: {plan.status}"
            if plan.status in ("SUCCEEDED", "FAILED", "PARTIAL_FAILED")
            else f"执行计划状态: {plan.status}"
        ),
    }
    if plan.status == "SUCCEEDED":
        result["next_step"] = (
            f"把 reply_template 原样发送到房间作为唯一回报——只发这一条（不要再补发"
            f"第二条状态汇报 / 参数明细 / 过程复述）：这是本次执行的完整结果，"
            "一个字都不要改：不改写审批人名（模板已含 Jun（@jun:hubtel.xyz）形态与"
            "自审批标注），不追加过程复述、步骤流水、扫描/轮询细节、历史计划说明或"
            f"重复回执。旧短语撞上新计划等碰撞场景：房间只发本回执，额外加一句"
            f"「本次执行的是计划 {plan.id[:8]}...（新短语），旧短语对应的计划未重复执行」"
            "即可，不要展开叙述判定过程。"
            "范围纪律：本回执只覆盖本计划。房间历史中未提及你的他人请求（无论部署/SQL/"
            "生产操作，也无论是否高危）一概不属于你的任务——不要在回执中列为待确认项、"
            "不要主动请缨建单、不要汇总房间待办；只有对方明确提及你或直接要求你处理时"
            "才接手。"
        )
    elif plan.status == "PARTIAL_FAILED":
        failed_keys = [s.step_key for s in plan.steps if s.status == "FAILED"]
        succeeded_keys = [s.step_key for s in plan.steps if s.status == "SUCCEEDED"]
        result["next_step"] = (
            f"计划 {plan.id} 部分失败（成功: {succeeded_keys or '无'}；失败: {failed_keys}）。"
            "失败计划是终态：不能重试 execute_plan、不能用旧短语创建新计划。"
            "严格按顺序执行，禁止跳步："
            "①【先回报】把 reply_template 原样发到房间（含失败步骤摘要与失败原因）——"
            "这一步必须先做，房间里的操作人员要先知道当前状况；"
            "②调用 ops.integration.save_lesson 回写踩坑"
            "（pattern/guidance/evidence 带计划ID）；"
            "③只有在①已经发出、且用户明确表态之后，才允许讨论补偿或重建计划"
            "（附件+消息同一条）获得新审批。"
            "严禁行为（2026-11-16 事故）：失败后在房间里一句话都不说就直接重新建单+执行，"
            "让前台操作人员完全不知道上一次已经部分执行过（附件已拉取、部分目标已变更）。"
            "明确禁止「静默重建」「悄悄重试」「换个计划ID再来一遍」——"
            "没有 ① 就没有 ③。"
            "范围纪律同成功场景：回执之外不汇总房间待办、不主动接手他人请求。"
        )
    elif plan.status == "FAILED":
        result["next_step"] = (
            f"计划 {plan.id} 执行失败：{plan.failure_reason or '见失败步骤 error_message'}。"
            "失败计划是终态：①【先回报】把 reply_template 原样发到房间（含失败原因）；"
            "②save_lesson 回写踩坑；③等用户明确表态后再讨论重建。"
            "严禁静默重建/悄悄重试：房间没有失败回执就不许开新计划（2026-11-16 事故）。"
        )
    else:
        result["next_step"] = f"计划 {plan.id} 状态 {plan.status}：等待执行完成或人工介入。"
    return result


def _execution_accepted_reply_template(plan) -> str:
    """异步受理回执：只说「已批准、后台执行中」，不播报过程。"""
    approver_display = _display_approver(plan.approved_by or "")
    if plan.temporary_grant_id:
        approver_display += "（临时自审批授权）"
    lines = [
        f"⏳ 计划已批准，后台执行中 `{plan.status}`",
        f"计划 `{plan.id[:8]}...`｜{len(plan.steps or [])} 个步骤",
        f"审批人：{approver_display}",
        f"对象：{plan.system_name or '-'} / {plan.service_name or '-'} / {plan.environment or '-'}",
        "",
        "（本条为受理回执，执行结果完成后另行回报）",
    ]
    return "\n".join(lines)


def _approval_execution_accepted(plan, job, mode: str, timed_out: bool = False) -> Dict[str, Any]:
    """受理回执：计划已批准并入队，步骤在后台执行，本轮不等待。"""
    return {
        "ok": True,
        "accepted": True,
        "completed": False,
        "timed_out": timed_out,
        "mode": mode,
        "plan_id": plan.id,
        "job_id": job.id,
        "execution_job_id": job.id,
        "job_status": job.status,
        "message_context": {
            "channel": plan.channel,
            "channel_account_id": plan.channel_account_id,
            "conversation_id": plan.conversation_id,
            "message_id": plan.request_message_id,
            "sender_id": plan.request_sender_id,
            "content_sha256": plan.content_sha256,
        },
        "plan_digest": plan.plan_digest,
        "status": plan.status,
        "approved_by": plan.approved_by,
        "approved_at": plan.approved_at.isoformat() if plan.approved_at else None,
        "failure_reason": None,
        "steps": [
            {
                "step_key": s.step_key,
                "action_type": s.action_type,
                "status": s.status,
                "result": None,
                "error_message": None,
                "attempt_count": s.attempt_count,
            }
            for s in plan.steps
        ],
        "reply_template": _execution_accepted_reply_template(plan),
        "message": f"执行计划已受理，后台执行中: {plan.id}",
        "next_step": (
            "把 reply_template 原样发送到房间作为唯一回报——只发这一条受理回执"
            "（不要再补发第二条状态汇报 / 参数明细 / 过程复述），发出后立即结束本轮。"
            "执行在后台进行：不要调用 ops.wait_job 或轮询等待，也不要在房间里播报进度。"
            f"后续只有在用户询问进度或收到完成通知时，才调用 ops.get_job_status(job_id={job.id})；"
            "查到终态后把 job.result 里的 reply_template 原样发到房间作为完成回执（同样只发一条）。"
        ),
    }


def _create_execution_job(plan, db):
    """入队一个 queued 的计划级 OperationJob，并关联到计划。"""
    from app.db.models import OperationJob

    job = OperationJob(
        job_type="execution_plan",
        source="execution_plan",
        source_tool="ops.approval.execute_plan",
        title=f"执行计划: {plan.id}",
        status="queued",
        progress=0,
        risk_level=plan.risk_level or "high",
        operator=plan.approved_by or "system",
        target=plan.system_name or None,
        request_json=plan.manifest or {},
    )
    db.add(job)
    db.flush()
    plan.execution_job_id = job.id
    db.commit()
    db.refresh(job)
    return job


def _sync_timeout_seconds(raw) -> float:
    """sync 模式等待上限：入参 > 环境变量 OPS_EXECUTE_PLAN_SYNC_TIMEOUT_SECONDS > 30s，夹在 1..600s。"""
    try:
        env_default = float(os.getenv("OPS_EXECUTE_PLAN_SYNC_TIMEOUT_SECONDS", "30"))
    except (TypeError, ValueError):
        env_default = 30.0
    value = env_default if raw in (None, "") else raw
    try:
        value = float(value)
    except (TypeError, ValueError):
        value = env_default
    return max(1.0, min(600.0, value))


def _wait_for_job(db, job_id: str, timeout_seconds: float) -> bool:
    """轮询后台 job 是否进入终态（success/failed）。超时返回 False，不取消后台执行。"""
    from app.db.models import OperationJob

    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    while True:
        db.expire_all()
        job = db.query(OperationJob).filter(OperationJob.id == job_id).first()
        if job is not None and job.status in ("success", "failed"):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)


def _execution_start_failed(plan, job, db, message: str) -> Dict[str, Any]:
    """后台线程起不来：job 与计划都置失败，不留永远 queued 的 job。"""
    reason = f"后台执行线程启动失败: {message}"
    job.status = "failed"
    job.progress = 100
    job.error_message = reason
    job.finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
    job.result_json = {
        "ok": False,
        "completed": True,
        "error": reason,
        "error_code": "execution_start_failed",
        "plan_id": plan.id,
        "status": "FAILED",
        "failure_reason": reason,
        "steps": [{"step_key": s.step_key, "status": s.status} for s in plan.steps],
    }
    plan.status = "FAILED"
    plan.failure_reason = reason
    db.commit()
    return {
        "ok": False,
        "error": reason,
        "error_code": "execution_start_failed",
        "plan_id": plan.id,
        "job_id": job.id,
        "execution_job_id": job.id,
        "plan_status": plan.status,
        "status": plan.status,
        "next_step": (
            "向房间回复一条简短说明（≤3 行）：计划已批准但后台执行未能启动，"
            "计划已置 FAILED。失败计划是终态：不能重试 execute_plan，也不能用旧短语建新计划；"
            "请用户重新发起请求生成新计划，不要静默重建。"
        ),
    }


@registry.register(
    name="ops.approval.execute_plan",
    title="执行已审批的执行计划",
    description="消费一次性确认短语（如「批准发布+健康检查 crypto-trader@test A3F9C2D1」），验证通过后将执行计划置为可执行并按冻结步骤顺序执行。默认异步（mode=async）：消费成功后立即入队并返回受理回执（job_id），步骤在后台执行，完成后用 ops.get_job_status(job_id) 查询（job.result 含完整回执）；mode=sync 时等待后台执行至多 timeout_seconds 秒后返回完整结果。安全门禁是确认短语本身（一次性、15 分钟过期、绑定房间+事件、内容指纹防跨计划复用），而非调用方 token scope，因此只需 ops:read。生产环境（environment=prod）另有第 4 层防护 strict_prod_confirmation：除短语外还必须回传 prepare_plan 返回的 prod_confirm_text（固定从句「我确认生产操作」），审批人也必须在同一条消息里同时给出该从句。",
    scopes=["ops:read"],
    risk="low",
    category="approval_execute",
    write=False,
    input_schema={
        "type": "object",
        "properties": {
            "plan_id": {"type": "string", "description": "执行计划 ID"},
            "short_code": {"type": "string", "description": "一次性确认短语，来自 prepare_plan 返回（如 批准发布+健康检查 crypto-trader@test A3F9C2D1）"},
            "prod_confirm_text": {"type": "string", "description": "生产环境额外确认从句（第 4 层）：environment 为生产时，prepare_plan 返回的 prod_confirm_text 给出固定中文（如 我确认生产操作），审批人必须在同一条消息里同时给出该从句与一次性短语。把从句原样放在这里；若审批人写成「批准 <短语> <从句>」整行，也可只把整行放进 short_code，系统会自动剥离从句。"},
            "mode": {
                "type": "string",
                "enum": ["async", "sync"],
                "default": "async",
                "description": "async（默认）：消费成功后立即入队并返回受理回执（job_id），步骤在后台执行；sync：等待后台执行至多 timeout_seconds 秒后返回完整结果。",
            },
            "timeout_seconds": {"type": "number", "description": "仅 mode=sync 生效：等待后台执行的上限秒数（默认 30，可用环境变量 OPS_EXECUTE_PLAN_SYNC_TIMEOUT_SECONDS 调整），夹在 1..600。超时返回受理回执，后台继续执行。"},
            "message_context": message_context_schema(),
            "approver_matrix_id": {"type": "string", "description": "审批人的 Matrix user ID"},
            "room_id": {"type": "string", "description": "Matrix 房间 ID"},
            "approval_event_id": {"type": "string", "description": "审批消息的 Matrix 事件 ID"},
        },
        "required": ["plan_id", "short_code"],
        "additionalProperties": False,
    },
)
def approval_execute_plan(args, ctx, db):
    """消费确认短语并执行已审批的计划。

    默认 mode=async：消费成功后入队并立即返回受理回执，步骤在后台线程执行；
    mode=sync：等待后台执行至多 timeout_seconds 秒（默认 30s），超时同样返回受理回执。
    默认值可用环境变量 OPS_EXECUTE_PLAN_DEFAULT_MODE 覆盖（应急回滚到同步）。
    """
    plan_id = args["plan_id"]
    mode = str(
        args.get("mode") or os.getenv("OPS_EXECUTE_PLAN_DEFAULT_MODE", "async") or "async"
    ).strip().lower()
    if mode not in ("async", "sync"):
        old_plan = db.query(ExecutionPlan).filter(ExecutionPlan.id == plan_id).first()
        return {
            "ok": False,
            "error": f"mode 只能是 async 或 sync，收到: {mode}",
            "error_code": "invalid_mode",
            "plan_id": plan_id,
            "plan_status": old_plan.status if old_plan else None,
            "next_step": (
                "用 mode=async（默认）或 mode=sync 重新调用 ops.approval.execute_plan；"
                "本次未消费确认短语，短语仍然有效，不要让用户重新审批。"
            ),
        }
    timeout_seconds = _sync_timeout_seconds(args.get("timeout_seconds"))
    approval_context = normalize_message_context(
        args.get("message_context") or {
            "room_id": args.get("room_id"),
            "request_event_id": args.get("approval_event_id"),
            "sender_matrix_id": args.get("approver_matrix_id"),
            "content_sha256": args.get("content_sha256") or "0" * 64,
        }
    )
    service = ExecutionPlanService(db)
    plan = service.consume(
        plan_id=args["plan_id"],
        short_code=args["short_code"],
        approver_matrix_id=approval_context.sender_id,
        room_id=approval_context.conversation_id,
        approval_event_id=approval_context.message_id,
        approval_context=approval_context,
        prod_confirm_text=args.get("prod_confirm_text"),
    )
    if not plan:
        # consume 失败的具体原因（短语碰撞/旧计划终态/过期/人不对/隔离拒绝…），
        # 供 Agent 生成一条准确、可行动的房间回复，而不是自由发挥长篇解释。
        reason = getattr(service, "last_consume_error", "") or "确认短语无效、已过期、已被消费、房间不匹配或计划内容已变化"
        old_plan = db.query(ExecutionPlan).filter(ExecutionPlan.id == args["plan_id"]).first()
        stale_hint = ""
        if old_plan and old_plan.status != "PENDING_APPROVAL":
            stale_hint = (
                f"该短语对应计划 {old_plan.id[:8]}... 当前状态 {old_plan.status}（终态，不会重复执行）。"
                "若用户意图是新一次部署：新附件+新请求会生成新计划与新短语，"
                "请用户回复新回执里的「批准 …」行即可，不要用旧短语。"
            )
        return {
            "ok": False,
            "error": reason,
            "error_code": "consume_failed",
            "plan_id": args["plan_id"],
            "plan_status": old_plan.status if old_plan else None,
            "stale_plan_hint": stale_hint,
            "next_step": (
                f"向房间回复一条简短说明（≤3 行）：短语消费失败原因={reason}。"
                + (f" {stale_hint}" if stale_hint else "")
                + "不要展开复述执行过程或历史计划细节。"
            ),
        }

    # 确认短语已一次性消费：入队 + 交给后台线程执行，本轮不再同步跑步骤
    from app.services.plan_execution_worker import start_plan_execution

    job = _create_execution_job(plan, db)
    try:
        start_plan_execution(plan.id, job.id, _approval_execution_result)
    except Exception as exc:
        return _execution_start_failed(plan, job, db, str(exc))

    if mode == "sync":
        if _wait_for_job(db, job.id, timeout_seconds):
            db.expire_all()
            plan = db.query(ExecutionPlan).filter(ExecutionPlan.id == plan_id).first()
            if not plan:
                return {
                    "ok": False,
                    "error": "执行器未找到执行计划（计划可能在 consume 与执行之间被并发删除）",
                    "error_code": "plan_missing",
                    "plan_id": plan_id,
                    "job_id": job.id,
                    "plan_status": None,
                    "next_step": "请用 ops.approval.list 查询该计划的当前状态；若已不存在，请用户重新发起部署请求生成新计划。",
                }
            result = _approval_execution_result(plan)
            result.update({
                "mode": "sync",
                "accepted": False,
                "timed_out": False,
                "job_id": job.id,
                "execution_job_id": job.id,
            })
            return result
        db.expire_all()
        plan = db.query(ExecutionPlan).filter(ExecutionPlan.id == plan_id).first() or plan
        return _approval_execution_accepted(plan, job, mode="sync", timed_out=True)

    return _approval_execution_accepted(plan, job, mode="async")


def _missing_plan_error(plan_id: str, db) -> dict:
    """执行计划 id 查不到时，先分辨是不是旧链路的发布计划。

    旧链路 ops.create_deploy_plan 写的是 tool_plans（plan_type=deploy/rollback），
    与本工具的 execution_plans 是两套表。直接回"执行计划不存在"会让调用方误判为
    数据丢失或接口故障（2026-09-24 实际踩到：id 5cbaf330... 无法 reject）。
    此处只做只读判定与说明，不提供旧链路的拒绝/删除能力。
    """
    from app.db.models import ToolPlan

    legacy = db.query(ToolPlan).filter(ToolPlan.id == plan_id).first()
    if legacy is not None:
        return {
            "ok": False,
            "plan_id": plan_id,
            "error": "该 id 属于旧链路的发布计划（tool_plans），不是审批执行计划，无法 reject",
            "legacy_plan": {
                "plan_type": legacy.plan_type,
                "status": legacy.status,
                "source_tool": legacy.source_tool,
                "system": legacy.system,
                "service": legacy.service,
                "environment": legacy.environment,
                "created_at": legacy.created_at,
            },
            "hint": (
                "旧链路（ops.create_deploy_plan）已按 L4 禁用且没有执行入口；查询用 "
                "ops.get_deploy_plan / ops.list_deploy_plans；确需清理请由管理员直接删除 "
                "tool_plans 表该行（execution_plans 侧无需处理）"
            ),
        }
    return {"ok": False, "error": "执行计划不存在", "plan_id": plan_id}


# ──────────────────────────────────────────────────────────────
# ops.approval.reject_plan — 拒绝执行计划
# ──────────────────────────────────────────────────────────────

@registry.register(
    name="ops.approval.reject_plan",
    title="拒绝执行计划",
    description="将一条待审批（PENDING_APPROVAL）的执行计划正式标记为 REJECTED 终态，阻止其后续执行。用于审批链路中把被否决/放弃的工单同步为已拒绝。幂等：非 PENDING_APPROVAL（含执行中 RUNNING、已终态）时原样返回当前状态，不产生副作用；仅 PENDING_APPROVAL 可被拒绝。需要 ops:write 权限并由调用方身份（rejected_by）记录审计。",
    scopes=["ops:write"],
    risk="medium",
    category="approval_reject",
    write=True,
    input_schema={
        "type": "object",
        "properties": {
            "plan_id": {"type": "string", "description": "待拒绝的执行计划 ID"},
            "reason": {"type": "string", "description": "拒绝原因（可选，落库为 failure_reason 以便审计）"},
            "message_context": message_context_schema(),
            "rejecter_matrix_id": {"type": "string", "description": "拒绝人的身份 ID（无 message_context 时使用，如 Matrix user ID / 用户名）"},
            "room_id": {"type": "string", "description": "来源房间 ID（兼容 legacy Matrix 调用）"},
            "request_event_id": {"type": "string", "description": "来源消息事件 ID（兼容 legacy Matrix 调用）"},
        },
        "required": ["plan_id"],
        "additionalProperties": False,
    },
)
def approval_reject_plan(args, ctx, db):
    """拒绝一条待审批的执行计划（幂等），记录拒绝者并可附拒绝原因。"""
    from app.db.models import ExecutionPlan

    plan = db.query(ExecutionPlan).filter(ExecutionPlan.id == args["plan_id"]).first()
    if not plan:
        return _missing_plan_error(args["plan_id"], db)

    if plan.status != "PENDING_APPROVAL":
        return {
            "ok": True,
            "plan_id": plan.id,
            "status": plan.status,
            "note": f"计划当前状态为 {plan.status}，仅 PENDING_APPROVAL 可拒绝，未做变更",
        }

    rejecter = ""
    reject_ctx = None
    raw_ctx = args.get("message_context")
    if raw_ctx:
        try:
            reject_ctx = normalize_message_context(raw_ctx)
            rejecter = reject_ctx.sender_id
        except ValueError:
            reject_ctx = None
    if not rejecter:
        rejecter = (
            args.get("rejecter_matrix_id")
            or args.get("approver_matrix_id")
            or getattr(ctx, "username", "")
            or "system"
        )

    service = ExecutionPlanService(db)
    plan = service.reject(
        plan_id=args["plan_id"],
        rejecter_matrix_id=rejecter,
        rejection_context=reject_ctx,
    )
    if not plan:
        current = (
            db.query(ExecutionPlan).filter(ExecutionPlan.id == args["plan_id"]).first()
        )
        status = current.status if current else "unknown"
        return {
            "ok": False,
            "error": f"拒绝失败：计划当前状态为 {status}，仅 PENDING_APPROVAL 可拒绝",
            "plan_id": args["plan_id"],
            "status": status,
        }

    reason = (args.get("reason") or "").strip()
    if reason:
        plan.failure_reason = reason
        db.commit()
        db.refresh(plan)

    return {
        "ok": True,
        "plan_id": plan.id,
        "status": plan.status,
        "rejected_by": plan.rejected_by,
        "rejected_at": plan.rejected_at.isoformat() if plan.rejected_at else None,
        "reason": reason or None,
    }


# ──────────────────────────────────────────────────────────────
# ops.approval.reject — 拒绝单动作工单
# ──────────────────────────────────────────────────────────────

@registry.register(
    name="ops.approval.reject",
    title="拒绝单动作工单",
    description="将一条待审批（PENDING_APPROVAL）的单动作工单（SERVICE_CONTROL / EXEC_REMOTE / FILE_UPLOAD）标记为 REJECTED 终态，阻止其被批准执行。与 ops.approval.reject_plan 互补：执行计划请改用 reject_plan，本工具只处理单动作工单。幂等：非 PENDING_APPROVAL（含执行中 RUNNING、已终态）时原样返回当前状态，不产生副作用；仅 PENDING_APPROVAL 可被拒绝。需要 ops:write 权限；拒绝人身份从 message_context.sender_id 推导（无上下文时回退 rejecter_matrix_id / 调用方身份）并落库为 rejected_by 供审计，可选 reason 落库为 failure_reason。",
    scopes=["ops:write"],
    risk="medium",
    category="approval_reject",
    write=True,
    input_schema={
        "type": "object",
        "properties": {
            "approval_id": {"type": "string", "description": "待拒绝的单动作工单 ID（可用 ops.approval.list 按 status=PENDING_APPROVAL 查询获得）"},
            "reason": {"type": "string", "description": "拒绝原因（可选，落库为 failure_reason 以便审计）"},
            "message_context": message_context_schema(),
            "rejecter_matrix_id": {"type": "string", "description": "拒绝人身份 ID（无 message_context 时使用，如 Matrix user ID / 用户名）"},
            "room_id": {"type": "string", "description": "来源房间 ID（兼容 legacy Matrix 调用）"},
            "request_event_id": {"type": "string", "description": "来源消息事件 ID（兼容 legacy Matrix 调用）"},
        },
        "required": ["approval_id"],
        "additionalProperties": False,
    },
)
def approval_reject(args, ctx, db):
    """拒绝一条待审批的单动作工单（幂等），记录拒绝者并可附拒绝原因。"""
    from app.db.models import AiActionApproval

    approval = db.query(AiActionApproval).filter(AiActionApproval.id == args["approval_id"]).first()
    if not approval:
        return {"ok": False, "error": "审批工单不存在", "approval_id": args["approval_id"]}

    if approval.status != "PENDING_APPROVAL":
        return {
            "ok": True,
            "approval_id": approval.id,
            "action_type": approval.action_type,
            "status": approval.status,
            "note": f"工单当前状态为 {approval.status}，仅 PENDING_APPROVAL 可拒绝，未做变更",
        }

    rejecter = ""
    reject_ctx = None
    raw_ctx = args.get("message_context")
    if raw_ctx:
        try:
            reject_ctx = normalize_message_context(raw_ctx)
            rejecter = reject_ctx.sender_id
        except ValueError:
            reject_ctx = None
    if not rejecter:
        rejecter = (
            args.get("rejecter_matrix_id")
            or getattr(ctx, "username", "")
            or "system"
        )

    service = ActionApprovalService(db)
    approval = service.reject(
        approval_id=args["approval_id"],
        rejecter_matrix_id=rejecter,
        rejection_context=reject_ctx,
    )
    if not approval:
        current = (
            db.query(AiActionApproval).filter(AiActionApproval.id == args["approval_id"]).first()
        )
        status = current.status if current else "unknown"
        return {
            "ok": False,
            "error": f"拒绝失败：工单当前状态为 {status}，仅 PENDING_APPROVAL 可拒绝",
            "approval_id": args["approval_id"],
            "status": status,
        }

    reason = (args.get("reason") or "").strip()
    if reason:
        approval.failure_reason = reason
        db.commit()
        db.refresh(approval)

    return {
        "ok": True,
        "approval_id": approval.id,
        "action_type": approval.action_type,
        "status": approval.status,
        "rejected_by": approval.rejected_by,
        "rejected_at": approval.rejected_at.isoformat() if approval.rejected_at else None,
        "reason": reason or None,
    }


# ──────────────────────────────────────────────────────────────
# ops.approval.temporary_access — 临时自审批授权
# ──────────────────────────────────────────────────────────────

@registry.register(
    name="ops.approval.temporary_access",
    title="管理临时自审批授权",
    description="为测试环境变更创建/确认/撤销/查询限时自审批授权。操作身份只从 message_context.sender_id 推导；仅配置的原始审批人能确认/撤销；授权只允许固定受益人、固定测试系统/环境、固定动作集与授权生命周期。确认码 15 分钟有效且仅能消费一次。query 操作按调用会话返回授权列表（含受益人/状态/有效期），不返回确认码。",
    scopes=["ops:read"],
    risk="low",
    category="approval_prepare",
    input_schema={
        "type": "object",
        "properties": {
            "operation": {
                "type": "string",
                "enum": ["request", "confirm", "revoke", "query"],
                "description": "操作类型：request 发起授权申请 / confirm 确认授权 / revoke 撤销授权 / query 查询授权（含受益人）",
            },
            "message_context": message_context_schema(),
            "system_name": {"type": "string", "description": "目标系统名（request 必填；query 可选过滤）"},
            "environment": {"type": "string", "description": "测试环境名（request 必填；query 可选过滤）"},
            "beneficiary_identity": {"type": "string", "description": "受益人 actor key，如 matrix:default:@user:example.org（request 必填；query 可选过滤）"},
            "allowed_actions": {
                "type": "array",
                "items": {"type": "string"},
                "description": "允许的自审批动作集（request 必填）：MATRIX_PULL / FILE_UPLOAD / RELEASE / SERVICE_CONTROL / HEALTH_CHECK",
            },
            "reason": {"type": "string", "description": "授权理由（request 必填）"},
            "duration_value": {"type": "integer", "description": "授权时长数值（request 可选，默认 1）"},
            "duration_unit": {"type": "string", "enum": ["day", "week"], "description": "授权时长单位（request 可选，默认 day）"},
            "grant_id": {"type": "string", "description": "授权 ID（confirm/revoke 必填；query 可选精确过滤）"},
            "short_code": {"type": "string", "description": "一次性确认码（confirm 必填）"},
            "revoke_reason": {"type": "string", "description": "撤销理由（revoke 可选）"},
            "status": {"type": "string", "enum": ["PENDING", "ACTIVE", "REVOKED", "EXPIRED"], "description": "query 状态过滤（可选）：PENDING 待确认 / ACTIVE 生效中 / REVOKED 已撤销 / EXPIRED 已过期"},
            "limit": {"type": "integer", "description": "query 返回数量上限（可选，默认 50，最大 200）"},
            "detail": {
                "type": "string",
                "enum": ["summary", "full"],
                "description": "query 返回粒度：summary（默认）只带决策所需字段；full 返回完整授权对象",
            },
        },
        "required": ["operation", "message_context"],
        "additionalProperties": False,
    },
)
def temporary_access(args, ctx, db):
    """临时自审批授权管理工具：request / confirm / revoke / query。

    操作身份只从 message_context.sender_id 推导；原始审批人从
    _lookup_approvers（数据库/Token 策略）解析，绝不信任消息文本里的用户名。
    query 按调用会话（channel+account+conversation）过滤授权记录，
    受益人字段原样返回，任何结果不包含确认码或其哈希。
    """
    from app.services.temporary_approval import TemporaryApprovalService

    operation = str(args.get("operation") or "").strip()
    if operation not in ("request", "confirm", "revoke", "query"):
        return {"ok": False, "error": "operation must be request, confirm, revoke or query"}

    try:
        message_context = normalize_message_context(args.get("message_context") or {})
    except (TypeError, ValueError) as exc:
        return {"ok": False, "error": f"invalid message_context: {exc}"}

    service = TemporaryApprovalService(db)

    if operation == "request":
        system_name = str(args.get("system_name") or "").strip()
        environment = str(args.get("environment") or "").strip()
        beneficiary = str(args.get("beneficiary_identity") or "").strip()
        allowed_actions = args.get("allowed_actions") or []
        reason = str(args.get("reason") or "").strip()
        if not system_name or not environment:
            return {"ok": False, "error": "system_name and environment are required for request"}
        if not beneficiary:
            return {"ok": False, "error": "beneficiary_identity is required for request"}
        if not isinstance(allowed_actions, list) or not allowed_actions:
            return {"ok": False, "error": "allowed_actions must not be empty"}
        if not reason:
            return {"ok": False, "error": "reason is required for request"}

        try:
            _enforce_system_room(message_context, system_name)
        except HTTPException as exc:
            return {"ok": False, "error": str(exc.detail)}

        try:
            approvers = _lookup_approvers(
                ctx,
                system_name,
                None,
                channel=message_context.channel,
                channel_account_id=message_context.channel_account_id,
            )
        except HTTPException as exc:
            return {"ok": False, "error": str(exc.detail)}
        if not approvers:
            return {"ok": False, "error": "no authorized approver is configured for this channel account"}

        try:
            grant, short_code = service.request(
                message_context=message_context,
                beneficiary_actor_key=beneficiary,
                system_name=system_name,
                environment_name=environment,
                allowed_actions=allowed_actions,
                reason=reason,
                authorized_identities=[
                    {
                        "channel": message_context.channel,
                        "channel_account_id": message_context.channel_account_id,
                        "sender_id": approver,
                    }
                    for approver in approvers
                ],
                duration_value=int(args.get("duration_value") or 1),
                duration_unit=str(args.get("duration_unit") or "day"),
            )
        except (ValueError, TypeError) as exc:
            return {"ok": False, "error": str(exc)}

        payload = grant.to_dict()
        if short_code:
            payload["short_code"] = short_code
        payload["ok"] = True
        payload["grant_id"] = payload.get("id")
        return payload

    if operation == "query":
        grant_id = str(args.get("grant_id") or "").strip()
        status = str(args.get("status") or "").strip()
        if status and status not in ("PENDING", "ACTIVE", "REVOKED", "EXPIRED"):
            return {"ok": False, "error": "status must be PENDING, ACTIVE, REVOKED or EXPIRED"}
        try:
            limit = int(args.get("limit") or 50)
        except (TypeError, ValueError):
            return {"ok": False, "error": "limit must be an integer"}
        if limit < 1:
            limit = 1
        limit = min(limit, 200)

        # 精确查询单条：仍强制会话作用域，防止跨会话按 ID 枚举授权记录。
        if grant_id:
            view = service.get(grant_id)
            if view is None:
                return {"ok": True, "total": 0, "items": [], "note": "grant not found"}
            if (
                view.channel != message_context.channel
                or view.channel_account_id != message_context.channel_account_id
                or view.conversation_id != message_context.conversation_id
            ):
                return {"ok": True, "total": 0, "items": [], "note": "grant not found"}
            if status and view.status != status:
                return {"ok": True, "total": 0, "items": []}
            items = [view]
        else:
            # 列表查询：按调用会话过滤（会话内可见该会话的全部授权，
            # 含他人作为受益人的记录——与 Web 管理端的登录可见性对齐）。
            system_id = None
            environment_id = None
            system_name = str(args.get("system_name") or "").strip()
            environment_name = str(args.get("environment") or "").strip()
            if system_name:
                from app.db.models import System, SystemEnvironment
                system = db.query(System).filter(System.name == system_name).first()
                if system is None:
                    return {"ok": False, "error": f"system does not exist: {system_name}"}
                system_id = system.id
                if environment_name:
                    environment = db.query(SystemEnvironment).filter(
                        SystemEnvironment.system_name == system.name,
                        SystemEnvironment.name == environment_name,
                    ).first()
                    if environment is None:
                        return {"ok": False, "error": f"environment does not exist: {environment_name}"}
                    environment_id = environment.id

            beneficiary = str(args.get("beneficiary_identity") or "").strip()
            items = service.list(
                status=status or None,
                limit=limit,
                channel=message_context.channel,
                channel_account_id=message_context.channel_account_id,
                conversation_id=message_context.conversation_id,
                beneficiary_actor_key=beneficiary or None,
                system_id=system_id,
                environment_id=environment_id,
            )

        # 默认摘要投影：列表里逐条回传完整授权对象（含消息 ID、摘要、审批人身份明细等）
        # 会让 agent 上下文迅速膨胀；决策所需字段保留，完整对象用 detail=full 取。
        summary_fields = (
            "id", "beneficiary_actor_key", "channel", "channel_account_id", "conversation_id",
            "system_id", "environment_id", "allowed_actions", "reason", "status",
            "starts_at", "expires_at", "requested_by_actor_key", "approved_by_actor_key",
            "revoked_by_actor_key", "revoked_at", "revoke_reason", "created_at",
        )
        full = str(args.get("detail") or "summary").strip().lower() == "full"
        payload_items = []
        for item in items:
            data = item.to_dict()
            payload_items.append(data if full else {k: data[k] for k in summary_fields if k in data})
        return {
            "ok": True,
            "total": len(items),
            "items": payload_items,
            **({"note": "摘要模式，仅含关键字段；需要完整授权对象传 detail=full"} if not full else {}),
        }

    if operation in ("confirm", "revoke"):
        grant_id = str(args.get("grant_id") or "").strip()
        if not grant_id:
            return {"ok": False, "error": "grant_id is required"}
        actor_key = message_context.actor_key

        if operation == "confirm":
            short_code = str(args.get("short_code") or "").strip()
            if not short_code:
                return {"ok": False, "error": "short_code is required for confirm"}
            confirmed = service.confirm(
                grant_id,
                short_code,
                actor_key=actor_key,
                message_context=message_context,
            )
            if confirmed is None:
                return {"ok": False, "error": "confirmation failed: invalid code, expired, wrong actor or wrong conversation"}
            payload = confirmed.to_dict()
            payload["ok"] = True
            payload["grant_id"] = payload.get("id")
            return payload

        reason = str(args.get("revoke_reason") or "").strip()
        revoked = service.revoke(
            grant_id,
            actor_key=actor_key,
            message_context=message_context,
            reason=reason,
        )
        if revoked is None:
            return {"ok": False, "error": "revoke failed: grant not found, not active, wrong actor or wrong conversation"}
        payload = revoked.to_dict()
        payload["ok"] = True
        payload["grant_id"] = payload.get("id")
        return payload

    return {"ok": False, "error": f"unsupported operation: {operation}"}
