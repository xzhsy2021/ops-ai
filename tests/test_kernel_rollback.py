"""Rollback / reboot / production-risk integration tests for kernel remediation."""
from __future__ import annotations

import uuid

import pytest

from app.db.base import Base, SessionLocal, engine
from app.db.migrations.runner import run_schema_migrations
from app.db.models import KernelBaseline, KernelRemediationEvent, Server, System, SystemEnvironment
from app.services.kernel_remediation import execute_kernel_action
from app.services.kernel_security import CVE_ID, production_server_names
from app.services.approval_executor import MultiTargetExecutionError

_RUN_ID = uuid.uuid4().hex[:8]


@pytest.fixture(scope="module")
def db():
    Base.metadata.create_all(engine)
    run_schema_migrations(engine)
    session = SessionLocal()
    yield session
    session.rollback()
    session.close()


BOOKWORM = 'PRETTY_NAME="Debian GNU/Linux 12 (bookworm)"\nVERSION_CODENAME=bookworm\nARCHITECTURE=amd64'
GRUB_CFG = (
    "menuentry 'Debian GNU/Linux' --class debian {\n"
    "linux /boot/vmlinuz-6.1.0-54-amd64 root=/dev/sda1 ro\n}\n"
    "submenu 'Advanced options' {\n"
    "menuentry 'Debian 12 old' {\nlinux /boot/vmlinuz-6.1.0-39-amd64 root=/dev/sda1\n}\n"
    "}\n"
)


def _evidence(state):
    kernel = state["kernel"]
    version = state["version"]
    conf = "install tls /bin/false\n" if state.get("mitigation_effective") else "@@MISSING"
    packages = state.get("dpkg") or ("linux-image-" + kernel + "\t" + version + "\tinstall ok installed\n")
    return (
        "@@FILE /etc/os-release\n" + BOOKWORM + "\n"
        "@@FILE /proc/sys/kernel/osrelease\n" + kernel + "\n"
        "@@FILE /proc/version\nLinux version " + kernel + " Debian " + version + "\n"
        "@@FILE /proc/modules\n" + state.get("modules", "") + "\n"
        "@@FILE /etc/modprobe.d/dirtywrap.conf\n" + conf + "\n"
        "@@DPKG\n" + packages + "@@APT\n@@BOOT\nvmlinuz-" + kernel + "\n"
    )


class Host:
    """Shared simulated host state across SSH reconnects."""

    def __init__(self, state):
        self.state = state
        self.connects = 0
        self.calls = []

    def connect(self, name):
        host = self
        self.connects += 1

        class Conn:
            def exec(self, command, timeout=30, on_output=None):
                return host.exec(command)

            def close(self):
                pass

        return Conn(), {"name": name}

    def reboot(self):
        st = self.state
        if st.get("reboot_to"):
            st["kernel"], st["version"] = st["reboot_to"]
        elif st.get("reboot_to_latest"):
            st["kernel"], st["version"] = "6.1.0-54-amd64", "6.1.195-1"

    def exec(self, command):
        st = self.state
        self.calls.append(command)
        if "@@FILE /etc/os-release" in command:
            return 0, _evidence(st), ""
        if command.strip() == "cat /proc/modules":
            return 0, st.get("modules", ""), ""
        if "grub.cfg" in command:
            return 0, st.get("grub", ""), ""
        if "install -d -m 0755 /etc/modprobe.d" in command:
            st["mitigation_effective"] = True
            return 0, "", ""
        if "grep -qxF" in command and "echo OK" in command:
            return 0, ("OK" if st.get("mitigation_effective") else "MISSING"), ""
        if "if [ -e /etc/modprobe.d/dirtywrap.conf ]" in command:
            return 0, ("install tls /bin/false\n" if st.get("mitigation_effective") else "@@MISSING"), ""
        if "modprobe -r tls" in command:
            st["modules"] = ""
            return 0, "", ""
        if "grep -vxF" in command:
            st["mitigation_effective"] = False
            return 0, "", ""
        if "systemctl list-units" in command:
            return 0, "@@SYSTEMD_RUNNING\nssh.service\ncron.service\n@@SYSTEMD_FAILED\n", ""
        if "docker ps" in command:
            return 0, "@@NO_DOCKER\n", ""
        if "pm2 jlist" in command:
            return 0, "@@NO_PM2\n", ""
        if command.startswith("grub-reboot"):
            st["next_entry"] = command.split()[1].strip("'")
            return 0, "", ""
        if command.strip() == "grub-editenv list":
            return 0, ("next_entry=" + st["next_entry"] + "\n") if st.get("next_entry") else "", ""
        if "reboot" in command:
            if "grub-reboot" not in command and "grub.cfg" not in command:
                self.reboot()
            return 0, "", ""
        return 0, "", ""


def _baseline(db, server):
    row = db.query(KernelBaseline).filter(KernelBaseline.server_name == server).first()
    if row:
        db.delete(row)
        db.commit()
    row = KernelBaseline(
        server_name=server, cve_id=CVE_ID, old_kernel="6.1.0-39-amd64", old_source_version="6.1.148-1",
        fixed_version="6.1.195-1", config_present=False, config_content="", installed_packages=[],
        old_boot_entry="Debian 12 old", old_boot_index="1>0",
    )
    db.add(row)
    db.commit()
    return row


def test_rollback_uses_recorded_boot_entry_and_restores_mitigation(db):
    server = "rollback-" + _RUN_ID
    _baseline(db, server)
    host = Host({
        "kernel": "6.1.0-54-amd64", "version": "6.1.195-1", "grub": GRUB_CFG,
        "mitigation_effective": False, "reboot_to": ("6.1.0-39-amd64", "6.1.148-1"),
    })
    result = execute_kernel_action(
        db, "KERNEL_ROLLBACK", {"old_kernel": "6.1.0-39-amd64", "drain_confirmed_by": "oncall"}, [server],
        operator="matrix:default:@approver", connect=host.connect,
    )
    first = result["results"][0]
    assert first["ok"] is True
    assert first["status"] == "ROLLED_BACK_UNPATCHED"
    assert first["requires_action"] is True
    assert first["running_kernel"] == "6.1.0-39-amd64"
    assert first["mitigation_effective"] is True
    assert any(c.startswith("grub-reboot") and "1>0" in c for c in host.calls)
    # mitigation after reboot is applied on a fresh connection
    assert host.connects >= 3
    events = db.query(KernelRemediationEvent).filter(KernelRemediationEvent.server_name == server).all()
    assert any(e.action_type == "KERNEL_ROLLBACK" and e.status == "ROLLED_BACK_UNPATCHED" for e in events)
    assert host.state["kernel"] == "6.1.0-39-amd64"


def test_rollback_blocks_when_boot_entry_no_longer_matches(db):
    server = "rollback-blocked-" + _RUN_ID
    _baseline(db, server)
    host = Host({"kernel": "6.1.0-54-amd64", "version": "6.1.195-1", "grub": "menuentry 'Only new' {\nlinux /boot/vmlinuz-6.1.0-54-amd64\n}\n"})
    with pytest.raises(MultiTargetExecutionError) as exc:
        execute_kernel_action(db, "KERNEL_ROLLBACK", {"drain_confirmed_by": "oncall"}, [server], connect=host.connect)
    entry = exc.value.execution_result["results"][0]
    assert entry["detail"]["status"] == "ROLLBACK_BLOCKED"
    assert not any(c.startswith("grub-reboot") for c in host.calls)
    assert not any("reboot" in c for c in host.calls)


def test_rollback_without_baseline_is_blocked(db):
    host = Host({"kernel": "6.1.0-54-amd64", "version": "6.1.195-1", "grub": GRUB_CFG})
    with pytest.raises(MultiTargetExecutionError) as exc:
        execute_kernel_action(db, "KERNEL_ROLLBACK", {"drain_confirmed_by": "oncall"}, ["no-baseline-" + _RUN_ID], connect=host.connect)
    assert exc.value.execution_result["results"][0]["detail"]["status"] == "ROLLBACK_BLOCKED"


def test_host_reboot_verifies_new_kernel_running(db):
    server = "reboot-" + _RUN_ID
    installed = ("linux-image-6.1.0-39-amd64\t6.1.148-1\tinstall ok installed\n"
                 "linux-image-6.1.0-54-amd64\t6.1.195-1\tinstall ok installed\n")
    host = Host({
        "kernel": "6.1.0-39-amd64", "version": "6.1.148-1", "dpkg": installed, "grub": GRUB_CFG,
        "reboot_to_latest": True,
    })
    result = execute_kernel_action(
        db, "HOST_REBOOT", {"reboot_timeout_seconds": 60, "drain_confirmed_by": "oncall"}, [server],
        operator="matrix:default:@approver", connect=host.connect,
    )
    first = result["results"][0]
    assert first["ok"] is True and first["status"] == "VERIFIED"
    assert first["running_kernel"] == "6.1.0-54-amd64"
    assert first["running_source_version"] == "6.1.195-1"
    assert result["status"] == "VERIFIED"
    assert host.state["kernel"] == "6.1.0-54-amd64"


def test_production_server_names_resolves_dict_entries(db):
    sid = "prod-id-" + _RUN_ID
    name = "prod-host-" + _RUN_ID
    sys_name = "kernel-risk-" + _RUN_ID
    db.add(System(name=sys_name, display_name=sys_name))
    db.add(Server(id=sid, name=name, host="192.0.2.99", port=22, user="root", status="online", metadata_json={"enabled": True}))
    db.add(SystemEnvironment(system_name=sys_name, name="prod", category="prod", servers=[{"id": sid}]))
    db.commit()
    try:
        names = production_server_names(db)
        assert name in names
        assert not any("{" in n for n in names)
    finally:
        db.query(SystemEnvironment).filter(SystemEnvironment.system_name == sys_name).delete()
        db.query(System).filter(System.name == sys_name).delete()
        db.query(Server).filter(Server.id == sid).delete()
        db.commit()
