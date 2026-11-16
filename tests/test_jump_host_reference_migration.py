from __future__ import annotations

import json

from sqlalchemy import create_engine, text


def _seed(engine, inline_jump_host, jump_host_name="tiaoban-new", with_jump_row=True):
    with engine.begin() as conn:
        server_meta = json.dumps({"inline_jump_host": inline_jump_host}, ensure_ascii=False)
        conn.execute(
            text(
                "INSERT INTO servers(id, name, host, port, user, key, jump_host, metadata_json) "
                "VALUES('srv-1', 'app-1', '10.0.0.5', 22, 'root', '~/.ssh/id_rsa', :jh, :meta)"
            ),
            {"jh": jump_host_name, "meta": server_meta},
        )
        if with_jump_row:
            conn.execute(
                text(
                    "INSERT INTO jump_hosts(id, name, host, port, user, key) "
                    "VALUES('jh-1', :name, '129.226.161.248', 33890, 'root', 'tiaobannew_1794721848')"
                ),
                {"name": jump_host_name},
            )


def _server_row(engine):
    with engine.begin() as conn:
        return conn.execute(
            text("SELECT jump_host, metadata_json FROM servers WHERE name='app-1'")
        ).mappings().first()


def test_inline_jump_host_snapshot_is_reduced_to_name_reference(tmp_path):
    from app.db.migrations.runner import (
        JUMP_HOST_REFERENCE_MIGRATION,
        run_schema_migrations,
    )
    from app.db.models import Base

    engine = create_engine(
        f"sqlite:///{tmp_path / 'jump_host_ref.db'}",
        connect_args={"check_same_thread": False},
    )
    try:
        Base.metadata.create_all(engine)
        _seed(
            engine,
            {
                "name": "tiaoban-new",
                "host": "129.226.161.248",
                "port": 33890,
                "username": "root",
                "key": "tiaoban-old-_stale",
                "password": None,
                "key_content": None,
            },
        )

        first = run_schema_migrations(engine)
        second = run_schema_migrations(engine)

        row = _server_row(engine)
        # The stale credential snapshot must be gone so the jump host table wins.
        assert json.loads(row["metadata_json"] or "{}") == {}
        # The name reference has to survive: ssh_client resolves it at connect time.
        assert row["jump_host"] == "tiaoban-new"

        assert JUMP_HOST_REFERENCE_MIGRATION["version"] in first
        assert JUMP_HOST_REFERENCE_MIGRATION["version"] not in second
    finally:
        engine.dispose()


def test_inline_jump_host_snapshot_is_kept_when_no_reference_resolves(tmp_path):
    from app.db.migrations.runner import run_schema_migrations
    from app.db.models import Base

    engine = create_engine(
        f"sqlite:///{tmp_path / 'jump_host_keep.db'}",
        connect_args={"check_same_thread": False},
    )
    try:
        Base.metadata.create_all(engine)
        # No jump_hosts/servers row can supply credentials for this name.
        _seed(
            engine,
            {"name": "ghost-jump", "host": "1.2.3.4", "key": "ghost-key"},
            jump_host_name="ghost-jump",
            with_jump_row=False,
        )

        run_schema_migrations(engine)

        row = _server_row(engine)
        meta = json.loads(row["metadata_json"] or "{}")
        assert meta["inline_jump_host"]["key"] == "ghost-key"
        assert row["jump_host"] == "ghost-jump"
    finally:
        engine.dispose()
