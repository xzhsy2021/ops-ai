from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


def _sqlite_session(tmp_path):
    from app.db.models import Base

    engine = create_engine(
        f"sqlite:///{tmp_path / 'tool_token_rotate.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    return engine, Session


def test_rotate_invalidates_old_secret_and_keeps_identity(tmp_path):
    """轮换必须：换哈希、换前缀、旧明文立即 401、id/owner/scopes 不变。"""
    from fastapi import HTTPException
    from app.services.tool_token import (
        create_tool_token,
        rotate_existing_token,
        validate_tool_token,
    )

    engine, Session = _sqlite_session(tmp_path)
    db = Session()
    try:
        created = create_tool_token(
            db,
            name="rotate-me",
            owner="alice",
            description="before",
            scopes=["ops:read", "audit:read"],
            allow_write=False,
            allow_prod=False,
            expires_in_days=30,
        )
        old_raw = created["token"]
        record = created["record"]
        token_id = record.id
        old_hash = record.token_hash
        old_prefix = record.token_prefix

        rotated = rotate_existing_token(db, record)
        new_raw = rotated["token"]
        assert new_raw != old_raw
        assert new_raw.startswith("ops_tool_")
        assert rotated["record"].id == token_id
        assert rotated["record"].owner == "alice"
        assert rotated["record"].scopes == ["ops:read", "audit:read"]
        assert rotated["record"].token_hash != old_hash
        assert rotated["record"].token_prefix != old_prefix
        # 轮换后未使用过，last_used_at 归零
        assert rotated["record"].last_used_at is None

        # 旧密钥必须失效
        try:
            validate_tool_token(db, old_raw)
        except HTTPException as exc:
            assert exc.status_code == 401
        else:  # pragma: no cover - 旧密钥仍然可用即为缺陷
            raise AssertionError("rotated-away token still authenticates")

        # 新密钥必须可用，并把 last_used_at 写回
        validated = validate_tool_token(db, new_raw)
        assert validated.id == token_id
        assert validated.last_used_at is not None
    finally:
        db.close()
        engine.dispose()


def test_rotate_does_not_leak_plaintext_into_serialized_record(tmp_path):
    """token_to_dict 只能给前缀，任何情况下都不能吐出可鉴权的明文。"""
    from app.services.tool_token import create_tool_token, rotate_existing_token, token_to_dict

    engine, Session = _sqlite_session(tmp_path)
    db = Session()
    try:
        created = create_tool_token(db, name="leak-check", owner="bob", scopes=["ops:read"])
        rotated = rotate_existing_token(db, created["record"])
        payload = token_to_dict(rotated["record"])
        assert rotated["token"] not in str(payload)
        assert payload["masked_value"] == f"{rotated['record'].token_prefix}..."
        assert "token_hash" not in payload
        assert "token" not in payload
    finally:
        db.close()
        engine.dispose()


def test_rotate_preserves_expiry_when_not_specified(tmp_path):
    from app.services.tool_token import create_tool_token, rotate_existing_token

    engine, Session = _sqlite_session(tmp_path)
    db = Session()
    try:
        created = create_tool_token(db, name="expiry", owner="carol", scopes=["ops:read"], expires_in_days=7)
        before = created["record"].expires_at
        rotated = rotate_existing_token(db, created["record"])
        assert rotated["record"].expires_at == before
        assert rotated["record"].expires_at is not None
    finally:
        db.close()
        engine.dispose()
