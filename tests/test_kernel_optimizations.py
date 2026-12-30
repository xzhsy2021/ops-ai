"""Tests for kernel remediation safety controls added after the online-impact review.

Covers per-host lock, maintenance window, install preflight / initramfs postcheck,
business-health gate around reboots, drain confirmation and MITIGATION_REMOVE.
Only local fake SSH hosts are used; nothing touches production.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.db.base import Base, SessionLocal, engine
from app.db.migrations.runner import run_schema_migrations
from app.db.models import KernelBaseline, KernelHostLock, KernelRemediationEvent
from app.services.approval_executor import MultiTargetExecutionError
from app.services import kernel_remediation as kr
from app.services.kernel_remediation import execute_kernel_action
from app.services.kernel_security import CVE_ID

_RUN_ID = uuid.uuid4().hex[:8]

BOOKWORM = 'PRETTY_NAME="Debian GNU/Linux 12 (bookworm)"\nVERSION_CODENAME=bookworm\nARCHITECTURE=amd64'
GRUB_CFG = (
    "menuentry 'Debian GNU/Linux' {\n"
    "linux /boot/vmlinuz-6.1.0-54-amd64 root=/dev/sda1 ro\n}\n"
    "menuentry 'Debian 12 old' {\nlinux /boot/vmlinuz-6.1.0-39-amd64 root=/dev/sda1\n}\n"
)


@pytest.fixture(scope="module")
def db():
    Base.metadata.create_all(engine)
    run_schema_migrations(engine)
    session = SessionLocal()
    yield session
    session.rollback()
    session.close()


def _evidence(st: dict) -> str:
    kernel, version = st["kernel"], st["version"]
    conf = "install tls /bin/false\n" if st.get("mitigation_effective") else "@@MISSING"
    dpkg = st.get("dpkg") or f"linux-image-{kernel}\t{version}\tinstall ok installed\n"
    boot = "vmlinuz-" + kernel + "\n"
    if not st.get("initrd_missing", True):
        boot += "initrd.img-" + kernel + "\n"
    return (
        "@@FILE /etc/os-release\n" + BOOKWORM + "\n"
        "@@FILE /proc/sys/kernel/osrelease\n" + kernel + "\n"
        "@@FILE /proc/version\nLinux version " + kernel + " Debian " + version + "\n"
        "@@FILE /proc/modules\n" + st.get("modules", "") + "\n"
        "@@FILE /etc/modprobe.d/dirtywrap.conf\n" + conf + "\n"
        "@@DPKG\n" + dpkg + "@@APT\n@@BOOT\n" + boot
    )


class FakeHost:
    """Stateful fake host across reconnects; records every remote command."""

    def __init__(self, **state):
        self.state = {
            "kernel": "6.1.0-39-amd64", "version": "6.1.148-1", "modules": "", "grub": GRUB_CFG,
            "root_free": 10 * 1024 ** 3, "boot_free": 2 * 1024 ** 3, "boot_mount": "/",
            "apt_locks": "", "dkms": "", "dkms_dirs": "", "sim_out": "", "initrd_missing": False,
            "systemd_running": ["ssh.service", "app.service"], "systemd_failed": [],
            "docker_available": False, "pm2_available": False,
        }
        self.state.update(state)
        self.calls: list[str] = []
        self.connects = 0

    def connect(self, name):
        host = self
        self.connects += 1

        class Conn:
            def exec(self, command, timeout=30, on_output=None):
                return host.exec(command)

            def close(self):
                pass

        return Conn(), {"name": name}

    def _reboot(self):
        st = self.state
        if st.get("reboot_to_latest"):
            st["kernel"], st["version"] = "6.1.0-54-amd64", "6.1.195-1"
        if "systemd_running_after" in st:
            st["systemd_running"] = st["systemd_running_after"]
        if "systemd_failed_after" in st:
            st["systemd_failed"] = st["systemd_failed_after"]
        if "docker_running_after" in st:
            st["docker_running"] = st["docker_running_after"]
        if "pm2_online_after" in st:
            st["pm2_online"] = st["pm2_online_after"]

    def exec(self, command):
        st = self.state
        self.calls.append(command)
        if "@@FILE /etc/os-release" in command:
            return 0, _evidence(st), ""
        if command.strip() == "cat /proc/modules":
            return 0, st.get("modules", ""), ""
        if "grub.cfg" in command and not command.startswith("grub-reboot"):
            return 0, st.get("grub", ""), ""
        if "install -d -m 0755 /etc/modprobe.d" in command:
            st["mitigation_effective"] = True
            return 0, "", ""
        if "grep -vxF" in command:
            st["mitigation_effective"] = False
            return 0, "", ""
        if "grep -qxF" in command and "echo OK" in command:
            return 0, ("OK" if st.get("mitigation_effective") else "MISSING"), ""
        if "if [ -e /etc/modprobe.d/dirtywrap.conf ]" in command:
            return 0, ("install tls /bin/false\n" if st.get("mitigation_effective") else "@@MISSING"), ""
        if "modprobe -r tls" in command:
            st["modules"] = ""
            return 0, "", ""
        if command.startswith("grub-reboot"):
            st["next_entry"] = command.split()[1].strip("'")
            return 0, "", ""
        if command.strip() == "grub-editenv list":
            return 0, ("next_entry=" + st["next_entry"] + "\n") if st.get("next_entry") else "", ""
        if "systemctl reboot || /sbin/reboot" in command:
            self._reboot()
            return 0, "", ""
        if command.startswith("LC_ALL=C df -PB1 / |"):
            return 0, f"{st['root_free']}\n", ""
        if "df -PB1 /boot" in command and "awk 'NR==2{print $4}'" in command:
            return 0, f"{st['boot_free']}\n", ""
        if "df -PB1 /boot" in command and "awk 'NR==2{print $6}'" in command:
            return 0, f"{st['boot_mount']}\n", ""
        if "command -v fuser" in command:
            if st.get("fuser_missing"):
                return 0, "@@NO_FUSER\n", ""
            return 0, (st.get("apt_locks") or "") + "\n", ""
        if "command -v dkms" in command:
            return 0, st.get("dkms", ""), ""
        if "test -d /var/lib/dkms" in command:
            return 0, st.get("dkms_dirs", ""), ""
        if "apt-get update -qq" in command:
            return 0, "", ""
        if "apt-cache policy" in command:
            return 0, "linux-image-amd64:\n  Installed: (none)\n  Candidate: 6.1.195-1\n", ""
        if "apt-get -s install" in command:
            return 0, st.get("sim_out", ""), ""
        if "apt-get install" in command:
            st["dpkg"] = "linux-image-6.1.0-54-amd64\t6.1.195-1\tinstall ok installed\n"
            return 0, "Setting up linux-image-6.1.0-54-amd64 ...\n", ""
        if "test -s /boot/initrd.img-" in command:
            return (1, "MISSING", "") if st.get("initrd_missing") else (0, "OK", "")
        if "systemctl list-units" in command:
            return 0, ("@@SYSTEMD_RUNNING\n" + "\n".join(st.get("systemd_running") or [])
                       + "\n@@SYSTEMD_FAILED\n" + "\n".join(st.get("systemd_failed") or []) + "\n"), ""
        if "docker ps" in command:
            if not st.get("docker_available"):
                return 0, "@@NO_DOCKER\n", ""
            return 0, "@@DOCKER\n" + "\n".join(st.get("docker_running") or []) + "\n", ""
        if "pm2 jlist" in command:
            if not st.get("pm2_available"):
                return 0, "@@NO_PM2\n", ""
            items = [{"name": n, "pm2_env": {"status": "online"}} for n in (st.get("pm2_online") or [])]
            return 0, "@@PM2\n" + json.dumps(items) + "\n", ""
        return 0, "", ""


def _server(tag: str) -> str:
    return f"{tag}-{_RUN_ID}"


def _fail(exc_info) -> dict:
    return exc_info.value.execution_result["results"][0]["detail"]


# ── per-host mutex ───────────────────────────────────────────────────────────
def test_host_lock_blocks_concurrent_operation_without_connecting(db):
    server = _server("locked")
    db.add(KernelHostLock(server_name=server, holder="other-operation", action_type="KERNEL_INSTALL",
                          acquired_at=datetime.now(timezone.utc).replace(tzinfo=None),
                          expires_at=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=10)))
    db.commit()
    host = FakeHost()
    with pytest.raises(MultiTargetExecutionError) as exc:
        execute_kernel_action(db, "TLS_MITIGATE", {}, [server], connect=host.connect)
    detail = _fail(exc)
    assert detail["status"] == "HOST_LOCKED"
    assert detail["holder"] == "other-operation"
    assert host.connects == 0 and host.calls == []
    row = db.query(KernelHostLock).filter(KernelHostLock.server_name == server).one()
    assert row.holder == "other-operation"  # foreign lock is never released by the loser


def test_host_lock_expires_and_is_released_after_success_or_failure(db):
    server = _server("lockexpired")
    db.add(KernelHostLock(server_name=server, holder="stale", action_type="KERNEL_INSTALL",
                          expires_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=1)))
    db.commit()
    host = FakeHost()
    result = execute_kernel_action(db, "TLS_MITIGATE", {}, [server], connect=host.connect)
    assert result["success_count"] == 1
    assert db.query(KernelHostLock).filter(KernelHostLock.server_name == server).first() is None

    failed_server = _server("lockreleased")
    bad = FakeHost(root_free=100)
    with pytest.raises(MultiTargetExecutionError) as exc:
        execute_kernel_action(db, "KERNEL_INSTALL", {}, [failed_server], connect=bad.connect)
    assert _fail(exc)["status"] == "PRECHECK_FAILED"
    assert db.query(KernelHostLock).filter(KernelHostLock.server_name == failed_server).first() is None


# ── maintenance window ───────────────────────────────────────────────────────
def test_window_closed_blocks_mutation_before_connecting(db, monkeypatch):
    server = _server("window")
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    params = {"not_before": (now + timedelta(hours=1)).isoformat() + "Z",
              "not_after": (now + timedelta(hours=2)).isoformat() + "Z"}
    host = FakeHost()
    monkeypatch.setattr(kr, "_utcnow", lambda: now)
    with pytest.raises(MultiTargetExecutionError) as exc:
        execute_kernel_action(db, "TLS_MITIGATE", params, [server], connect=host.connect)
    detail = _fail(exc)
    assert detail["status"] == "WINDOW_CLOSED"
    assert host.connects == 0
    assert db.query(KernelHostLock).filter(KernelHostLock.server_name == server).first() is None


def test_normalize_window_validation_and_inside_window_allowed(db, monkeypatch):
    now = datetime(2026, 12, 19, 12, 0)
    with pytest.raises(ValueError):
        kr.normalize_kernel_parameters("TLS_MITIGATE", {"not_before": now.isoformat()}, ["s1"], now=now)
    with pytest.raises(ValueError):
        kr.normalize_kernel_parameters("TLS_MITIGATE", {"not_before": now.isoformat(),
            "not_after": (now + timedelta(hours=13)).isoformat()}, ["s1"], now=now)
    frozen = kr.normalize_kernel_parameters("TLS_MITIGATE", {"not_before": now.isoformat(),
        "not_after": (now + timedelta(hours=2)).isoformat()}, ["s1"], now=now)
    assert frozen["not_before"].endswith("Z") and frozen["not_after"].endswith("Z")

    server = _server("windowopen")
    host = FakeHost()
    live = datetime.now(timezone.utc).replace(tzinfo=None)
    monkeypatch.setattr(kr, "_utcnow", lambda: live)
    open_params = {"not_before": (live - timedelta(minutes=5)).isoformat() + "Z",
                   "not_after": (live + timedelta(minutes=30)).isoformat() + "Z"}
    result = execute_kernel_action(db, "TLS_MITIGATE", open_params, [server], connect=host.connect)
    assert result["success_count"] == 1 and host.connects >= 1


# ── install preflight / postcheck ────────────────────────────────────────────
def test_install_preflight_blocks_low_disk_without_touching_apt(db):
    server = _server("lowdisk")
    host = FakeHost(root_free=1024)
    with pytest.raises(MultiTargetExecutionError) as exc:
        execute_kernel_action(db, "KERNEL_INSTALL", {}, [server], connect=host.connect)
    detail = _fail(exc)
    assert detail["status"] == "PRECHECK_FAILED" and detail["changed"] is False
    assert any("free space" in f for f in detail["failures"])
    assert not any("apt-get" in c for c in host.calls)


def test_install_preflight_blocks_boot_partition_dkms_and_apt_locks(db):
    server = _server("precheck")
    cases = [
        (dict(boot_mount="/boot", boot_free=100), "free space on /boot"),
        (dict(dkms="nvidia 535.104, 5.15.0-91-generic, x86_64: installed\n"), "DKMS"),
        (dict(apt_locks="/var/lib/dpkg/lock"), "apt/dpkg lock"),
    ]
    for state, needle in cases:
        host = FakeHost(**state)
        with pytest.raises(MultiTargetExecutionError) as exc:
            execute_kernel_action(db, "KERNEL_INSTALL", {}, [server + needle[:3]], connect=host.connect)
        assert _fail(exc)["status"] == "PRECHECK_FAILED", needle
        assert any(needle in f for f in _fail(exc)["failures"])
        assert not any("apt-get" in c for c in host.calls)


def test_install_blocks_when_apt_simulation_reports_uninstallable_package(db):
    server = _server("simfail")
    host = FakeHost(sim_out="Some packages could not be installed.\nThe following packages have unmet dependencies:\n linux-image-amd64 : Depends: linux-image-6.1.0-54-amd64 but it is not going to be installed\nE: Unable to correct problems\n")
    with pytest.raises(MultiTargetExecutionError) as exc:
        execute_kernel_action(db, "KERNEL_INSTALL", {}, [server], connect=host.connect)
    detail = _fail(exc)
    assert detail["status"] == "PRECHECK_FAILED" and detail["changed"] is False
    assert not any(c.startswith("DEBIAN_FRONTEND=noninteractive apt-get install") for c in host.calls)


def test_install_success_reports_preflight_and_initramfs(db):
    server = _server("installok")
    host = FakeHost()
    result = execute_kernel_action(db, "KERNEL_INSTALL", {}, [server], connect=host.connect)
    first = result["results"][0]
    assert first["ok"] is True and first["status"] == "PATCHED_INSTALLED"
    assert first["changed"] is True and first["requires_reboot"] is True
    assert first["initramfs"]["ok"] is True
    assert first["preflight_checks"]["root_free_bytes"] == 10 * 1024 ** 3


def test_install_flags_missing_initramfs_as_postcheck_failure(db):
    server = _server("initrd")
    host = FakeHost(initrd_missing=True)
    with pytest.raises(MultiTargetExecutionError) as exc:
        execute_kernel_action(db, "KERNEL_INSTALL", {}, [server], connect=host.connect)
    detail = _fail(exc)
    assert detail["status"] == "INSTALL_POSTCHECK_FAILED"
    assert detail["changed"] is True and detail["requires_reboot"] is True
    assert detail["initramfs"]["ok"] is False


# ── business-health gate around restarts ─────────────────────────────────────
def _installed_state(**extra):
    state = {
        "dpkg": ("linux-image-6.1.0-39-amd64\t6.1.148-1\tinstall ok installed\n"
                 "linux-image-6.1.0-54-amd64\t6.1.195-1\tinstall ok installed\n"),
        "reboot_to_latest": True,
    }
    state.update(extra)
    return state


def test_host_reboot_precheck_blocks_on_failed_unit_without_rebooting(db):
    server = _server("healthpre")
    host = FakeHost(**_installed_state(systemd_failed=["broken.service"]))
    with pytest.raises(MultiTargetExecutionError) as exc:
        execute_kernel_action(db, "HOST_REBOOT", {"drain_confirmed_by": "oncall", "reboot_timeout_seconds": 60}, [server], connect=host.connect)
    detail = _fail(exc)
    assert detail["status"] == "BUSINESS_HEALTH_PRECHECK_FAILED" and detail["changed"] is False
    assert not any("systemctl reboot" in c for c in host.calls)
    assert host.state["kernel"] == "6.1.0-39-amd64"


def test_host_reboot_precheck_requires_a_readable_service_inventory(db):
    server = _server("healthnone")
    host = FakeHost(**_installed_state(systemd_running=[], systemd_failed=[]))
    # No units reported is still "systemd available"; instead simulate systemd and
    # docker/pm2 being absent entirely.
    def no_systemd(command):
        if "systemctl list-units" in command:
            return 0, "@@NO_SYSTEMD\n", ""
        return host.__class__.exec(host, command)
    host.exec = no_systemd
    with pytest.raises(MultiTargetExecutionError) as exc:
        execute_kernel_action(db, "HOST_REBOOT", {"drain_confirmed_by": "oncall", "reboot_timeout_seconds": 60}, [server], connect=host.connect)
    detail = _fail(exc)
    assert detail["status"] == "BUSINESS_HEALTH_PRECHECK_FAILED"
    assert any("no service inventory" in p for p in detail["business_health"]["problems"])
    assert not any("systemctl reboot" in c for c in host.calls)


def test_host_reboot_fails_when_service_disappears_after_reboot(db):
    server = _server("healthpost")
    host = FakeHost(**_installed_state(systemd_running_after=["ssh.service"]))
    with pytest.raises(MultiTargetExecutionError) as exc:
        execute_kernel_action(db, "HOST_REBOOT", {"drain_confirmed_by": "oncall", "reboot_timeout_seconds": 60}, [server], connect=host.connect)
    detail = _fail(exc)
    assert detail["status"] == "BUSINESS_HEALTH_FAILED"
    assert detail["changed"] is True and detail["requires_action"] is True
    assert detail["running_kernel"] == "6.1.0-54-amd64"
    health = detail["business_health"]
    assert health["verified"] is False
    assert any("app.service" in p for p in health["problems"])
    assert host.state["kernel"] == "6.1.0-54-amd64"


def test_host_reboot_success_reports_business_health(db):
    server = _server("healthok")
    host = FakeHost(**_installed_state(systemd_running_after=["ssh.service", "app.service"]))
    result = execute_kernel_action(db, "HOST_REBOOT", {"drain_confirmed_by": "oncall", "reboot_timeout_seconds": 60}, [server], connect=host.connect)
    first = result["results"][0]
    assert first["status"] == "VERIFIED"
    assert first["business_health"]["verified"] is True
    assert "app.service" in first["business_health"]["pre"]["systemd"]["running"]


def test_docker_and_pm2_services_must_survive_reboot(db):
    server = _server("healthdocker")
    host = FakeHost(**_installed_state(
        docker_available=True, docker_running=["api|running", "redis|running"],
        docker_running_after=["api|running"], pm2_available=True,
        pm2_online=["worker", "scheduler"], pm2_online_after=["worker"],
    ))
    with pytest.raises(MultiTargetExecutionError) as exc:
        execute_kernel_action(db, "HOST_REBOOT", {"drain_confirmed_by": "oncall", "reboot_timeout_seconds": 60}, [server], connect=host.connect)
    detail = _fail(exc)
    assert detail["status"] == "BUSINESS_HEALTH_FAILED"
    problems = " ".join(detail["business_health"]["problems"])
    assert "redis" in problems and "scheduler" in problems


def test_rollback_precheck_blocks_when_host_unhealthy(db):
    server = _server("rollbackhealth")
    row = KernelBaseline(server_name=server, cve_id=CVE_ID, old_kernel="6.1.0-39-amd64", old_source_version="6.1.148-1",
                         fixed_version="6.1.195-1", config_present=False, config_content="", installed_packages=[],
                         old_boot_entry="Debian 12 old", old_boot_index="1")
    db.add(row)
    db.commit()
    host = FakeHost(kernel="6.1.0-54-amd64", version="6.1.195-1", systemd_failed=["broken.service"])
    with pytest.raises(MultiTargetExecutionError) as exc:
        execute_kernel_action(db, "KERNEL_ROLLBACK", {"drain_confirmed_by": "oncall", "reboot_timeout_seconds": 60}, [server], connect=host.connect)
    detail = _fail(exc)
    assert detail["status"] == "BUSINESS_HEALTH_PRECHECK_FAILED"
    assert not any(c.startswith("grub-reboot") for c in host.calls)


# ── MITIGATION_REMOVE ────────────────────────────────────────────────────────
def test_mitigation_remove_blocks_while_kernel_still_vulnerable(db):
    server = _server("rmblocked")
    host = FakeHost(mitigation_effective=True)
    with pytest.raises(MultiTargetExecutionError) as exc:
        execute_kernel_action(db, "MITIGATION_REMOVE", {}, [server], connect=host.connect)
    detail = _fail(exc)
    assert detail["status"] == "MITIGATION_REMOVE_BLOCKED"
    assert host.state["mitigation_effective"] is True
    assert not any("grep -vxF" in c for c in host.calls)


def test_mitigation_remove_succeeds_only_on_fixed_running_kernel(db):
    server = _server("rmok")
    host = FakeHost(kernel="6.1.0-54-amd64", version="6.1.195-1", mitigation_effective=True)
    result = execute_kernel_action(db, "MITIGATION_REMOVE", {}, [server], connect=host.connect)
    first = result["results"][0]
    assert first["status"] == "MITIGATION_REMOVED" and first["changed"] is True
    assert first["mitigation_effective"] is False and result["status"] == "MITIGATION_REMOVED"
    assert host.state["mitigation_effective"] is False
    event = db.query(KernelRemediationEvent).filter(KernelRemediationEvent.server_name == server).one()
    assert event.action_type == "MITIGATION_REMOVE" and event.status == "MITIGATION_REMOVED"

    again = execute_kernel_action(db, "MITIGATION_REMOVE", {}, [server], connect=host.connect)
    assert again["results"][0]["status"] == "MITIGATION_REMOVED" and again["results"][0]["changed"] is False
