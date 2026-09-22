"""路由票据短引用（ref:<token>）契约测试。

背景（2026-09-16 实测）：agent 要在 ops.routing.resolve_message_target 与
ops.approval.prepare_plan 之间原样搬运 800+ 字符的不透明票据，5 次调用里 4 次在
固定偏移把 1 个字符抄错（routing_config_revision 里的 `d` 抄成 `:`），HMAC 验签
失败 → prepare_plan 403 → 执行计划根本建不出来（用户侧看起来就是"审批执行报错的
计划"）。

修复（不放松任何校验）：
1. 签名 payload 不再包含全局 routing_config_revision——它本来就不参与校验
   （见 verify_ticket），却白占 60+ 字符，且正是被抄错的那个字段；
2. 新增 ticket_ref 短引用（ref:<22 字符>）：prepare_* 的 routing_ticket 可直接传它，
   OPS 查表还原票据后走**完全相同**的 verify_ticket 校验（签名/过期/消息上下文/
   系统/服务逐项硬校验）；
3. 验签失败时报错分诊到「签名校验未通过」并给出改用 ref 的动作，不再笼统地说
   "票据无法解析"导致 agent 反复重抄同一串长票据。
"""
import base64
import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.models import RoutingTicketRef
from app.services.message_context import MessageContext
from app.services.qclaw_routing import inspect_ticket, verify_ticket
from app.services.tool_adapters import approval_tools
from app.services.tool_registry import register_builtin_tools
from tests.test_multichannel_routing_tools import _identity

register_builtin_tools()

STRONG_KEY = "routing-ticket-ref-test-key-0123456789abcdef"
MSG = "智能助手AIbot 量化测试环境 检查链路 使用ops能力操作"
ROOM = "!ref-test-room:hubtel.xyz"
EVENT = "$ref-test-event:hubtel.xyz"
SENDER = "@jack.han:hubtel.xyz"
REF_PREFIX = "ref:"


@pytest.fixture(autouse=True)
def _routing_config(monkeypatch):
    monkeypatch.setattr(
        "app.services.qclaw_routing.QCLAW_APPROVAL_SIGNING_KEY", STRONG_KEY
    )
    monkeypatch.setattr(
        approval_tools,
        "get_all_systems",
        lambda: {
            "crypto-trader": {
                "message_routing": {
                    "enabled": True,
                    "aliases": ["量化"],
                    "keywords": ["量化测试"],
                    "priority": 10,
                    "approvers": [_identity("matrix", SENDER, account="default")],
                },
                "services": [],
            }
        },
    )


@pytest.fixture()
def db(tmp_path):
    from app.db.base import Base

    engine = create_engine(
        f"sqlite:///{tmp_path / 'ticket_ref.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autocommit=False, autoflush=False)()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _ctx():
    from app.services.tool_context import ToolContext

    return ToolContext(auth_type="tool_token", scopes=["ops:read"])


def _message_context(message_text=MSG, *, room=ROOM, event=EVENT, sender=SENDER):
    return {
        "channel": "matrix",
        "channel_account_id": "default",
        "conversation_id": room,
        "message_id": event,
        "sender_id": sender,
        "content_sha256": hashlib.sha256(message_text.encode("utf-8")).hexdigest(),
    }


def _resolve(db, *, message_text=MSG, room=ROOM, event=EVENT):
    return approval_tools.routing_resolve_message_target(
        {
            "message_text": message_text,
            "message_context": _message_context(message_text, room=room, event=event),
        },
        _ctx(),
        db,
    )


def _prepare_args(result, *, ticket=None, context=None, system_name="crypto-trader"):
    return {
        "message_context": dict(context or result["message_context"]),
        "routing_ticket": ticket or result["ticket_ref"],
        "system_name": system_name,
        "environment": "test",
    }


def test_resolve_returns_short_ticket_ref(db):
    """resolve 同时返回短引用，长度只有完整票据的约 1/30，且能查回同一张票据。"""
    result = _resolve(db)
    assert result["system_name"] == "crypto-trader"
    ref = result["ticket_ref"]
    assert ref.startswith(REF_PREFIX)
    assert len(ref) == len(REF_PREFIX) + 22
    assert len(ref) * 10 < len(result["ticket"])

    row = db.query(RoutingTicketRef).filter(RoutingTicketRef.ref == ref[len(REF_PREFIX):]).first()
    assert row is not None
    assert row.ticket == result["ticket"]


def test_ticket_payload_no_longer_carries_routing_revision(db):
    """#3：签名 payload 不再带全局 revision 快照（该字段本就不参与校验）。"""
    result = _resolve(db)
    payload, reason = inspect_ticket(result["ticket"])
    assert reason == "ok"
    assert "routing_config_revision" not in payload
    assert payload["system_name"] == "crypto-trader"
    assert payload["message_context"] == result["message_context"]
    # revision 仍由 resolve 结果单独返回，信息不丢失
    assert len(result["routing_config_revision"]) == 64


def test_prepare_accepts_ticket_ref_with_identical_digest_semantics(db):
    """ref 路径与完整票据路径等价：digest 仍是完整票据的 sha256。"""
    result = _resolve(db)
    ref_context, _, ref_digest = approval_tools._validated_prepare_ticket(
        _prepare_args(result), _ctx(), db
    )
    full_context, _, full_digest = approval_tools._validated_prepare_ticket(
        _prepare_args(result, ticket=result["ticket"]), _ctx(), db
    )
    expected = hashlib.sha256(result["ticket"].encode("utf-8")).hexdigest()
    assert ref_digest == full_digest == expected
    assert ref_context.to_dict() == full_context.to_dict() == result["message_context"]


def test_prepare_rejects_unknown_ref(db):
    result = _resolve(db)
    with pytest.raises(HTTPException) as exc:
        approval_tools._validated_prepare_ticket(
            _prepare_args(result, ticket="ref:not-a-real-token"), _ctx(), db
        )
    assert exc.value.status_code == 403
    assert "短引用无效或已过期" in exc.value.detail


def test_prepare_rejects_expired_ref(db):
    result = _resolve(db)
    token = result["ticket_ref"][len(REF_PREFIX):]
    row = db.query(RoutingTicketRef).filter(RoutingTicketRef.ref == token).first()
    row.expires_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=1)
    db.commit()

    with pytest.raises(HTTPException) as exc:
        approval_tools._validated_prepare_ticket(_prepare_args(result), _ctx(), db)
    assert exc.value.status_code == 403
    # 过期行顺手清理
    assert db.query(RoutingTicketRef).filter(RoutingTicketRef.ref == token).first() is None


def test_ref_is_not_a_verification_bypass(db):
    """ref 只是查表键：换成别的消息上下文依旧 403（票据硬校验未被绕过）。"""
    result = _resolve(db)
    other = _message_context(room="!other-room:hubtel.xyz")
    with pytest.raises(HTTPException) as exc:
        approval_tools._validated_prepare_ticket(
            _prepare_args(result, context=other), _ctx(), db
        )
    assert exc.value.status_code == 403
    assert "消息上下文不一致" in exc.value.detail


def test_ref_rejects_tampered_system_binding(db):
    """ref 也不能跨系统复用：system_name 不符即 403。"""
    result = _resolve(db)
    with pytest.raises(HTTPException) as exc:
        approval_tools._validated_prepare_ticket(
            _prepare_args(result, system_name="payment"), _ctx(), db
        )
    assert exc.value.status_code == 403
    assert "system_name 不一致" in exc.value.detail


def test_corrupted_ticket_reports_signature_and_points_to_ref(db):
    """#4：抄错 1 个字符 → 报错点名签名不符，并指向 ref 而不是让人重抄长串。"""
    result = _resolve(db)
    payload_b64, signature = result["ticket"].rsplit(".", 1)
    mid = len(payload_b64) // 2
    replacement = "A" if payload_b64[mid] != "A" else "B"
    broken = payload_b64[:mid] + replacement + payload_b64[mid + 1:] + "." + signature

    with pytest.raises(HTTPException) as exc:
        approval_tools._validated_prepare_ticket(
            _prepare_args(result, ticket=broken), _ctx(), db
        )
    assert exc.value.status_code == 403
    assert "签名校验未通过" in exc.value.detail
    assert "ticket_ref" in exc.value.detail


def test_truncated_ticket_reports_format_failure(db):
    """截断票据给出格式类分诊（不再是笼统"无法解析"）。"""
    result = _resolve(db)
    with pytest.raises(HTTPException) as exc:
        approval_tools._validated_prepare_ticket(
            _prepare_args(result, ticket=result["ticket"][:40]), _ctx(), db
        )
    assert exc.value.status_code == 403
    assert "签名校验未通过" in exc.value.detail or "票据格式非法" in exc.value.detail


def test_legacy_ticket_with_routing_revision_still_verifies():
    """升级不打断在途流程：旧格式（payload 带 revision）的票据仍能验签。"""
    now = datetime.now(timezone.utc)
    payload = {
        "message_context": _message_context(),
        "system_name": "crypto-trader",
        "service_name": None,
        "routing_config_revision": "f" * 64,
        "issued_at": now.isoformat(),
        "expires_at": (now + timedelta(seconds=900)).isoformat(),
        "nonce": "0" * 32,
    }
    payload_b64 = base64.urlsafe_b64encode(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).decode("ascii")
    signature = hmac.new(STRONG_KEY.encode(), payload_b64.encode("ascii"), hashlib.sha256).hexdigest()

    assert verify_ticket(
        f"{payload_b64}.{signature}",
        expected_message_context=MessageContext.from_dict(_message_context()),
        expected_system_name="crypto-trader",
        expected_service_name=None,
    ) is True
