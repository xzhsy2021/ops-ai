from __future__ import annotations


def test_hop_chain_resolves_jump_host_from_its_own_table(monkeypatch):
    """Servers only store the bastion *name*; the hop must resolve via jump_hosts."""
    from app.services import remote_access

    monkeypatch.setattr(
        remote_access,
        "get_jump_host_by_name",
        lambda name: {
            "name": name,
            "host": "129.226.161.248",
            "port": 33890,
            "user": "root",
            "key": "tiaobannew_1794721848",
        },
    )
    monkeypatch.setattr(remote_access, "get_server_by_name", lambda name: None)

    hops = remote_access.resolve_hop_chain({"name": "app-1", "jump_host": "tiaoban-new"})

    assert len(hops) == 1
    assert hops[0]["name"] == "tiaoban-new"
    assert hops[0]["host"] == "129.226.161.248"
    assert hops[0]["port"] == 33890
    assert hops[0]["username"] == "root"
    # Audit display must never leak bastion credentials.
    assert "key" not in hops[0]


def test_hop_chain_falls_back_to_servers_table(monkeypatch):
    from app.services import remote_access

    monkeypatch.setattr(remote_access, "get_jump_host_by_name", lambda name: None)
    monkeypatch.setattr(
        remote_access,
        "get_server_by_name",
        lambda name: {"name": name, "host": "47.86.9.194", "port": 22, "user": "root", "key": "greathub_rsa"},
    )

    hops = remote_access.resolve_hop_chain({"name": "app-1", "jump_host": "tiaobanji"})

    assert hops == [
        {
            "host": "47.86.9.194",
            "name": "tiaobanji",
            "port": 22,
            "username": "root",
            "auth_mode": "key_file",
            "auth_mode_label": "private_key_file",
        }
    ]


def test_hop_chain_keeps_bare_name_when_nothing_resolves(monkeypatch):
    from app.services import remote_access

    monkeypatch.setattr(remote_access, "get_jump_host_by_name", lambda name: None)
    monkeypatch.setattr(remote_access, "get_server_by_name", lambda name: None)

    hops = remote_access.resolve_hop_chain({"name": "app-1", "jump_host": "ghost"})

    assert hops == [{"host": "ghost", "name": "ghost"}]
