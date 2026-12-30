"""Dirty Wrap (CVE-2026-145930) assessment, version and parameter-freezing tests."""
from datetime import datetime, timedelta, timezone

import pytest

from app.services.kernel_security import (
    CVE_ID,
    assess_from_sections,
    compare_debian_versions,
    summarize_assessments,
    version_at_least,
)
from app.services import kernel_remediation as kr
from app.services.kernel_remediation import parse_grub_entries


def _sections(*, os_release, release, proc_version, modules="", conf="@@MISSING", dpkg="", apt=""):
    return (
        "@@FILE /etc/os-release\n" + os_release + "\n"
        "@@FILE /proc/sys/kernel/osrelease\n" + release + "\n"
        "@@FILE /proc/version\n" + proc_version + "\n"
        "@@FILE /proc/modules\n" + modules + "\n"
        "@@FILE /etc/modprobe.d/dirtywrap.conf\n" + conf + "\n"
        "@@DPKG\n" + dpkg + "\n"
        "@@APT\n" + apt + "\n"
    )

BOOKWORM = "PRETTY_NAME=\"Debian GNU/Linux 12 (bookworm)\"\nVERSION_CODENAME=bookworm\nARCHITECTURE=amd64"
TRIXIE = "PRETTY_NAME=\"Debian GNU/Linux 13 (trixie)\"\nVERSION_CODENAME=trixie\nARCHITECTURE=amd64"


def test_debian_version_ordering():
    assert compare_debian_versions("6.1.195-1", "6.1.190-1") > 0
    assert compare_debian_versions("6.1.195-1", "6.1.195-1") == 0
    assert compare_debian_versions("6.1.195-1", "6.1.195-2") < 0
    assert version_at_least("6.12.122-1", "6.12.122-1")
    assert not version_at_least("6.1.148-1", "6.1.195-1")
    assert not version_at_least("", "6.1.195-1")
    assert version_at_least("1:6.1.195-1", "6.1.195-1")
    assert compare_debian_versions("6.1.195~rc1-1", "6.1.195-1") < 0


def test_vulnerable_bookworm_p0_when_tls_loaded():
    dpkg = "linux-image-6.1.0-39-amd64\t6.1.148-1\tinstall ok installed"
    text = _sections(
        os_release=BOOKWORM, release="6.1.0-39-amd64",
        proc_version="Linux version 6.1.0-39-amd64 (debian-kernel@lists.debian.org) #1 SMP Debian 6.1.148-1 (2025-08-26)",
        modules="tls 135168 0 - Live 0x0000000000000000\n",
        dpkg=dpkg,
    )
    a = assess_from_sections(text, server="s1", production=False)
    assert a.release_codename == "bookworm"
    assert a.fixed_version == "6.1.195-1"
    assert a.running_source_version == "6.1.148-1"
    assert a.status == "VULNERABLE"
    assert a.risk == "P0"
    assert a.tls_loaded and a.tls_refcount == 0
    assert a.mitigation_present is False and a.mitigation_effective is False
    assert a.requires_action is True
    assert a.to_dict()["cve_id"] == CVE_ID


def test_patched_installed_is_not_fixed():
    dpkg = (
        "linux-image-6.1.0-39-amd64\t6.1.148-1\tinstall ok installed\n"
        "linux-image-6.1.0-54-amd64\t6.1.195-1\tinstall ok installed"
    )
    text = _sections(
        os_release=BOOKWORM, release="6.1.0-39-amd64",
        proc_version="Linux version 6.1.0-39-amd64 Debian 6.1.148-1",
        dpkg=dpkg,
        conf="install tls /bin/false\n",
    )
    a = assess_from_sections(text, server="s2", production=True)
    assert a.status == "PATCHED_INSTALLED"
    assert a.patched_kernel_installed is True
    assert a.risk == "P1"
    assert a.requires_action is True
    assert a.mitigation_effective is True


def test_fixed_running_is_none_even_with_tls_loaded():
    dpkg = "linux-image-6.1.0-54-amd64\t6.1.195-1\tinstall ok installed"
    text = _sections(
        os_release=BOOKWORM, release="6.1.0-54-amd64",
        proc_version="Linux version 6.1.0-54-amd64 Debian 6.1.195-1",
        modules="tls 135168 0 - Live 0x0\n", dpkg=dpkg,
    )
    a = assess_from_sections(text, server="s3", production=True)
    assert a.status == "FIXED_RUNNING"
    assert a.risk == "NONE"
    assert a.requires_action is False


def test_trixie_fixed_threshold_from_proc_version_fallback():
    text = _sections(
        os_release=TRIXIE, release="6.12.0-1-cloud-amd64",
        proc_version="Linux version 6.12.0-1-cloud-amd64 Debian 6.12.107-1",
    )
    a = assess_from_sections(text, server="s4")
    assert a.fixed_version == "6.12.122-1"
    assert a.status == "VULNERABLE"
    assert a.risk == "P2"


def test_unknown_release_is_unknown_p1():
    text = _sections(
        os_release="PRETTY_NAME=\"Debian GNU/Linux 11 (bullseye)\"\nVERSION_CODENAME=bullseye",
        release="5.10.0-1-amd64", proc_version="Linux version 5.10.0-1-amd64",
    )
    a = assess_from_sections(text, server="s5")
    assert a.status == "UNKNOWN"
    assert a.risk == "P1"
    assert a.requires_action is True
    assert any("unsupported" in e for e in a.errors)


def test_mitigation_rule_requires_exact_install_line():
    dpkg = "linux-image-6.1.0-39-amd64\t6.1.148-1\tinstall ok installed"
    comment_only = _sections(
        os_release=BOOKWORM, release="6.1.0-39-amd64",
        proc_version="Linux version 6.1.0-39-amd64 Debian 6.1.148-1",
        dpkg=dpkg, conf="# install tls /bin/false\n",
    )
    a = assess_from_sections(comment_only, server="s6")
    assert a.mitigation_effective is False
    blacklist = _sections(
        os_release=BOOKWORM, release="6.1.0-39-amd64",
        proc_version="Linux version 6.1.0-39-amd64 Debian 6.1.148-1",
        dpkg=dpkg, conf="blacklist tls\n",
    )
    b = assess_from_sections(blacklist, server="s6")
    assert b.mitigation_effective is False
    exact = _sections(
        os_release=BOOKWORM, release="6.1.0-39-amd64",
        proc_version="Linux version 6.1.0-39-amd64 Debian 6.1.148-1",
        dpkg=dpkg, conf="install tls /bin/false\n",
    )
    c = assess_from_sections(exact, server="s6")
    assert c.mitigation_effective is True


def test_summarize_groups_status_and_risk():
    items = [
        {"status": "VULNERABLE", "risk": "P0", "requires_action": True, "exception_status": ""},
        {"status": "PATCHED_INSTALLED", "risk": "P1", "requires_action": True, "exception_status": "ACTIVE"},
        {"status": "FIXED_RUNNING", "risk": "NONE", "requires_action": False, "exception_status": ""},
    ]
    s = summarize_assessments(items)
    assert s["total"] == 3
    assert s["by_risk"] == {"P0": 1, "P1": 1, "NONE": 1}
    assert s["requires_action"] == 2
    assert s["exceptions_active"] == 1


# ── parameter freezing ──

def test_normalize_install_rejects_unknown_package():
    with pytest.raises(ValueError):
        kr.normalize_kernel_parameters("KERNEL_INSTALL", {"packages": ["nginx"]}, ["s1"])


def test_normalize_install_defaults():
    with pytest.raises(ValueError):
        kr.normalize_kernel_parameters("KERNEL_INSTALL", {}, ["s1", "s1"])
    p = kr.normalize_kernel_parameters("KERNEL_INSTALL", {}, ["s1"])
    assert p["targets"] == ["s1"]
    assert p["packages"] == ["linux-image-amd64"]
    assert p["cve_id"] == CVE_ID


def test_normalize_reboot_single_target_only():
    with pytest.raises(ValueError):
        kr.normalize_kernel_parameters("HOST_REBOOT", {}, ["s1", "s2"])
    with pytest.raises(ValueError):
        kr.normalize_kernel_parameters("HOST_REBOOT", {}, ["s1"])  # drain_confirmed_by required
    p = kr.normalize_kernel_parameters("HOST_REBOOT", {"drain_confirmed_by": "oncall"}, ["s1"])
    assert p["reboot_timeout_seconds"] == 600
    assert p["drain_confirmed_by"] == "oncall"
    with pytest.raises(ValueError):
        kr.normalize_kernel_parameters("HOST_REBOOT", {"drain_confirmed_by": "oncall", "reboot_timeout_seconds": 5}, ["s1"])


def test_normalize_exception_requires_future_due_date():
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    past = (now - timedelta(days=1)).isoformat()
    future = (now + timedelta(days=7)).isoformat()
    base = {"owner": "alice", "compensating_control": "egress blocked", "reason": "vendor patch pending"}
    with pytest.raises(ValueError):
        kr.normalize_kernel_parameters("KERNEL_EXCEPTION", {**base, "due_at": past}, ["s1"], now=now)
    too_far = (now + timedelta(days=181)).isoformat()
    with pytest.raises(ValueError):
        kr.normalize_kernel_parameters("KERNEL_EXCEPTION", {**base, "due_at": too_far}, ["s1"], now=now)
    ok = kr.normalize_kernel_parameters("KERNEL_EXCEPTION", {**base, "due_at": future}, ["s1"], now=now)
    assert ok["owner"] == "alice" and ok["due_at"], ok
    with pytest.raises(ValueError):
        kr.normalize_kernel_parameters("KERNEL_EXCEPTION", {**base, "due_at": future}, ["s1", "s2"], now=now)


def test_grub_entry_parser_nested_menus():
    cfg = (
        "menuentry 'Debian GNU/Linux' --class debian $menuentry_id_option 'gnulinux-simple' {\n"
        "\tlinux /boot/vmlinuz-6.1.0-54-amd64 root=/dev/sda1 ro\n}\n"
        "submenu 'Advanced options' {\n"
        "menuentry 'Debian 12 old' {\n\tlinux /boot/vmlinuz-6.1.0-39-amd64 root=/dev/sda1\n}\n"
        "}\n"
    )
    entries = parse_grub_entries(cfg)
    assert {"index": "0", "title": "Debian GNU/Linux", "kernel": "6.1.0-54-amd64"} in entries
    assert any(e["index"] == "1>0" and e["kernel"] == "6.1.0-39-amd64" for e in entries)
    assert kr._pick_boot_entry(entries, "6.1.0-39-amd64")["index"] == "1>0"
    assert kr._pick_boot_entry(entries, "6.1.0-1-amd64") is None
