"""Channel-neutral approval lifecycle with Matrix compatibility at the boundary."""
import hashlib
import hmac
import json
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_
from sqlalchemy.orm import Session

from app.core.config import QCLAW_APPROVAL_TTL_SECONDS
from app.db.models import AiActionApproval
from app.services.approval_phrase import (
    PROD_CONFIRM_CLAUSE,
    build_approval_phrase,
    split_prod_confirmation,
)
from app.services.message_context import MessageContext, normalize_identity, normalize_message_context


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _canonical_json(data: dict) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _context(value, *, room_id=None, request_event_id=None, content_sha256=None, sender_id="legacy-requester") -> MessageContext:
    if value is not None:
        return normalize_message_context(value)
    if not room_id or not request_event_id or not content_sha256:
        raise ValueError("message_context is required")
    legacy_hash = content_sha256
    if not isinstance(legacy_hash, str) or len(legacy_hash) != 64 or any(
        char not in "0123456789abcdefABCDEF" for char in legacy_hash
    ):
        legacy_hash = hashlib.sha256(str(legacy_hash).encode("utf-8")).hexdigest()
    return MessageContext(
        channel="matrix",
        channel_account_id="default",
        conversation_id=room_id,
        message_id=request_event_id,
        sender_id=sender_id,
        content_sha256=legacy_hash,
    )


def compute_action_digest(
    action_type: str,
    room_id: str | None = None,
    request_event_id: str | None = None,
    content_sha256: str | None = None,
    system_name: str = "",
    service_name: str | None = None,
    environment: str = "",
    targets: list[str] | None = None,
    action_parameters: dict | None = None,
    routing_config_revision: str = "",
    message_context: MessageContext | dict | None = None,
) -> str:
    context = _context(
        message_context,
        room_id=room_id,
        request_event_id=request_event_id,
        content_sha256=content_sha256,
    )
    manifest = {
        "action_type": action_type,
        "message_context": context.to_dict(),
        "system_name": system_name,
        "service_name": service_name,
        "environment": environment,
        "targets": sorted(targets or []),
        "action_parameters": action_parameters or {},
        "routing_config_revision": routing_config_revision,
    }
    return hashlib.sha256(_canonical_json(manifest).encode("utf-8")).hexdigest()


def _hash_approval_code(code: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", code.encode(), salt.encode(), 100000)
    return f"pbkdf2_sha256${salt}${digest.hex()}"


def _verify_approval_code(code: str, stored_hash: str) -> bool:
    try:
        _, salt, hash_hex = stored_hash.split("$", 2)
        digest = hashlib.pbkdf2_hmac("sha256", code.encode(), salt.encode(), 100000)
        return hmac.compare_digest(digest.hex(), hash_hex)
    except Exception:
        return False


def _identity_keys(values: list[dict] | None) -> set[str]:
    return {
        f"{item['channel']}:{item['channel_account_id']}:{item['sender_id']}"
        for item in values or []
        if isinstance(item, dict)
    }


def _request_actor_key(approval: AiActionApproval) -> str | None:
    sender_id = str(approval.request_sender_id or "").strip()
    if not sender_id:
        return None
    prefix = f"{approval.channel}:{approval.channel_account_id}:"
    if sender_id.startswith(prefix):
        return sender_id
    return f"{prefix}{sender_id}"


def _legacy_actor_key(value: str) -> str:
    value = str(value or "").strip()
    if value.startswith("matrix:default:"):
        return value
    return f"matrix:default:{value}"


def _stored_context(approval: AiActionApproval) -> MessageContext | None:
    if not all(
        getattr(approval, field, None)
        for field in (
            "channel",
            "channel_account_id",
            "conversation_id",
            "request_message_id",
            "request_sender_id",
            "content_sha256",
        )
    ):
        return None
    return MessageContext(
        channel=approval.channel,
        channel_account_id=approval.channel_account_id,
        conversation_id=approval.conversation_id,
        message_id=approval.request_message_id,
        sender_id=approval.request_sender_id,
        content_sha256=approval.content_sha256,
    )


class ActionApprovalService:
    def __init__(self, db: Session):
        self.db = db
        # 消费失败的具体原因（与 ExecutionPlanService 同口径），供调用方生成
        # 可行动的回复而不是笼统的"无效短语"。
        self.last_consume_error = ""

    def prepare(
        self,
        action_type: str,
        tool_name: str,
        room_id: str | None = None,
        request_event_id: str | None = None,
        content_sha256: str | None = None,
        system_name: str = "",
        service_name: str | None = None,
        environment: str = "",
        targets: list[str] | None = None,
        action_parameters: dict | None = None,
        routing_config_revision: str = "",
        routing_ticket_digest: str = "",
        risk_level: str = "high",
        ai_reason: str = "",
        package_name: str | None = None,
        package_sha256: str | None = None,
        package_size_bytes: int | None = None,
        authorized_matrix_users: list[str] | None = None,
        *,
        message_context: MessageContext | dict | None = None,
        authorized_identities: list[dict | str] | None = None,
        temporary_grant_id: str | None = None,
    ) -> tuple[AiActionApproval, str]:
        context = _context(
            message_context,
            room_id=room_id,
            request_event_id=request_event_id,
            content_sha256=content_sha256,
        )
        if authorized_identities is None and authorized_matrix_users is not None:
            authorized_identities = authorized_matrix_users
        legacy_matrix_compat = (
            message_context is None
            and authorized_identities is None
            and authorized_matrix_users is None
        )
        identities = [normalize_identity(item) for item in (authorized_identities or [])]
        if message_context is not None and authorized_identities is None and authorized_matrix_users is None:
            raise ValueError("authorized approvers must not be empty")
        if (authorized_identities is not None or authorized_matrix_users is not None) and not identities:
            raise ValueError("authorized approvers must not be empty")
        digest = compute_action_digest(
            action_type=action_type,
            system_name=system_name,
            service_name=service_name,
            environment=environment,
            targets=targets,
            action_parameters=action_parameters,
            routing_config_revision=routing_config_revision,
            message_context=context,
        )
        existing = self.db.query(AiActionApproval).filter(
            and_(AiActionApproval.action_digest == digest, AiActionApproval.status == "PENDING_APPROVAL")
        ).first()
        if existing:
            return existing, ""
        # 描述性确认短语：批准<动作> <system>@<env> <指纹8>（指纹绑定 action_digest）
        short_code = build_approval_phrase(
            action_types=[action_type],
            system_name=system_name,
            environment=environment,
            digest=digest,
        )
        approval = AiActionApproval(
            action_type=action_type,
            tool_name=tool_name,
            status="PENDING_APPROVAL",
            action_digest=digest,
            approval_code_hash=_hash_approval_code(short_code),
            room_id=context.conversation_id,
            request_event_id=context.message_id,
            content_sha256=context.content_sha256,
            channel=context.channel,
            channel_account_id=context.channel_account_id,
            conversation_id=context.conversation_id,
            request_message_id=context.message_id,
            request_sender_id=context.sender_id,
            authorized_identities=identities,
            temporary_grant_id=temporary_grant_id,
            requested_by=context.actor_key,
            routing_ticket_digest=routing_ticket_digest,
            routing_config_revision=routing_config_revision,
            expires_at=_utcnow() + timedelta(seconds=QCLAW_APPROVAL_TTL_SECONDS),
            risk_level=risk_level,
            ai_reason=ai_reason,
            package_name=package_name,
            package_sha256=package_sha256,
            package_size_bytes=package_size_bytes,
            request_payload={
                "system_name": system_name,
                "service_name": service_name,
                "environment": environment,
                "targets": sorted(targets or []),
                "action_parameters": action_parameters or {},
                "authorized_matrix_users": [item["sender_id"] for item in identities],
                "legacy_matrix_compat": legacy_matrix_compat,
            },
        )
        self.db.add(approval)
        self.db.commit()
        self.db.refresh(approval)
        return approval, short_code

    def consume(
        self,
        approval_id: str,
        short_code: str,
        approver_matrix_id: str | None = None,
        room_id: str | None = None,
        approval_event_id: str | None = None,
        *,
        approval_context: MessageContext | dict | None = None,
        digest: str | None = None,
        prod_confirm_text: str | None = None,
    ) -> AiActionApproval | None:
        approval = self.db.query(AiActionApproval).filter(AiActionApproval.id == approval_id).first()
        if not approval or approval.status != "PENDING_APPROVAL" or approval.consumed_at is not None:
            return None

        # 生产额外确认从句的**剥离**先做（纯函数、无副作用）：审批人可能把
        # 「批准 <短语> 我确认生产操作」整行照抄，剥离后短语哈希才能对上。
        # 是否**要求**从句放到有效期校验之后判定（见下方第 4 层），否则过期
        # 工单会被报成"缺从句"，且不再流转为 EXPIRED。
        stripped_code, prod_clause_ok = split_prod_confirmation(short_code, prod_confirm_text)
        if not _verify_approval_code(stripped_code, approval.approval_code_hash or ""):
            self.last_consume_error = "确认短语与工单不匹配"
            return None
        context = _context(
            approval_context,
            room_id=room_id,
            request_event_id=approval_event_id,
            content_sha256=approval.content_sha256 or "0" * 64,
            sender_id=approver_matrix_id or "",
        )
        if (approval.channel, approval.channel_account_id, approval.conversation_id) != (
            context.channel, context.channel_account_id, context.conversation_id
        ):
            return None
        request_actor_key = _request_actor_key(approval)
        authorized_keys = _identity_keys(approval.authorized_identities)
        from app.services.kernel_security import KERNEL_ACTION_TYPES
        if str(approval.action_type or "").upper() in KERNEL_ACTION_TYPES:
            # 内核变更的高风险动作只允许独立审批人批准；既不能走临时自审批授权，
            # 也不能让请求人本人消费自己的工单（即使被配置在 authorized_identities 中）。
            if approval.temporary_grant_id:
                self.last_consume_error = "内核变更禁止使用临时自审批授权，需独立审批人批准"
                return None
            if request_actor_key == context.actor_key:
                self.last_consume_error = "内核变更必须由独立审批人批准（请求人不能自批）"
                return None
        if request_actor_key == context.actor_key:
            # 自审批路径：请求方==消费方时。若审批绑定了临时授权（temporary_grant_id
            # 非空），必须校验授权仍活跃——即使消费方在 authorized_keys 中（受益人
            # 也会被加入 authorized_keys），否则过期授权下受益人会被误放行。未绑定
            # 临时授权时，仅当消费方是配置的原始审批人（在 authorized_identities 中）
            # 才放行，否则拒绝（防止非审批人申请人自批）。
            if approval.temporary_grant_id:
                from app.services.temporary_approval import TemporaryApprovalService
                payload = approval.request_payload or {}
                grant_service = TemporaryApprovalService(self.db)
                if not grant_service.is_self_approval_allowed(
                    actor_key=context.actor_key,
                    system_name=payload.get("system_name") or "",
                    environment_name=payload.get("environment") or "",
                    action_types=[approval.action_type],
                    message_context=context,
                ):
                    return None
                if grant_service.get_active_grant(
                    actor_key=context.actor_key,
                    system_name=payload.get("system_name") or "",
                    environment_name=payload.get("environment") or "",
                    message_context=context,
                ) is None:
                    return None
            elif context.actor_key in authorized_keys:
                pass
            else:
                return None
        elif not approval.authorized_identities:
            if not (approval.request_payload or {}).get("legacy_matrix_compat"):
                return None
        elif context.actor_key not in authorized_keys:
            return None
        stored_context = _stored_context(approval)
        if stored_context is None:
            return None
        payload = approval.request_payload or {}
        expected_digest = compute_action_digest(
            action_type=approval.action_type,
            system_name=payload.get("system_name") or "",
            service_name=payload.get("service_name"),
            environment=payload.get("environment") or "",
            targets=payload.get("targets") or [],
            action_parameters=payload.get("action_parameters") or {},
            routing_config_revision=approval.routing_config_revision or "",
            message_context=stored_context,
        )
        if expected_digest != approval.action_digest:
            return None
        if digest is not None and digest != approval.action_digest:
            return None
        if approval.expires_at and _utcnow() > approval.expires_at:
            approval.status = "EXPIRED"
            self.db.commit()
            self.last_consume_error = "确认短语已过期"
            return None

        # 第 4 层（strict_prod_confirmation）：生产环境除一次性短语外还必须有
        # 额外确认从句。位置刻意放在有效期校验之后——先如实报告"已过期/已消费"，
        # 再把"缺从句"作为执行前的最后一道拦阻。
        from app.services.tool_policy import strict_prod_confirmation_required

        payload_env = str(payload.get("environment") or "")
        if not prod_clause_ok and strict_prod_confirmation_required(self.db, payload_env):
            self.last_consume_error = (
                f"生产环境（{payload_env}）需要额外确认从句「{PROD_CONFIRM_CLAUSE}」："
                "审批消息必须同时包含一次性短语与该从句，缺一不可。"
            )
            return None

        now = _utcnow()
        result = self.db.query(AiActionApproval).filter(
            and_(AiActionApproval.id == approval_id, AiActionApproval.status == "PENDING_APPROVAL", AiActionApproval.consumed_at.is_(None))
        ).update({
            "status": "EXECUTING",
            "approved_by": context.actor_key,
            "approval_event_id": context.message_id,
            "approval_message_id": context.message_id,
            "approved_at": now,
            "consumed_at": now,
        }, synchronize_session=False)
        self.db.commit()
        if not result:
            return None
        self.db.refresh(approval)
        return approval

    def reject(
        self,
        approval_id: str,
        rejecter_matrix_id: str,
        *,
        rejection_context: MessageContext | dict | None = None,
    ) -> AiActionApproval | None:
        approval = self.db.query(AiActionApproval).filter(AiActionApproval.id == approval_id).first()
        if not approval or approval.status != "PENDING_APPROVAL":
            return None
        approval.status = "REJECTED"
        if rejection_context is not None:
            context = normalize_message_context(rejection_context)
            approval.rejected_by = context.actor_key
            approval.approval_message_id = context.message_id
        else:
            approval.rejected_by = _legacy_actor_key(rejecter_matrix_id)
        approval.rejected_at = _utcnow()
        self.db.commit()
        self.db.refresh(approval)
        return approval

    def expire_stale(self) -> int:
        count = self.db.query(AiActionApproval).filter(
            and_(AiActionApproval.status == "PENDING_APPROVAL", AiActionApproval.expires_at < _utcnow())
        ).update({"status": "EXPIRED"}, synchronize_session=False)
        self.db.commit()
        return count

    def get(self, approval_id: str) -> AiActionApproval | None:
        return self.db.query(AiActionApproval).filter(AiActionApproval.id == approval_id).first()
