"""Dirty Wrap (CVE-2026-145930) kernel exposure assessment and exception ledger helpers.

This module is read-only towards remote hosts: it only parses evidence gathered by
read-only commands (os-release, /proc/*, modprobe config, dpkg-query, apt-cache).
Local DB helpers record exceptions and assessments; they never touch a server.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

CVE_ID = "CVE-2026-145930"

# Debian security tracker fixed source versions for Dirty Wrap (kTLS sk_msg).
# Keys are the VERSION_CODENAME from /etc/os-release.
FIXED_SOURCE_VERSIONS: dict[str, str] = {
    "bookworm": "6.1.195-1",
    "trixie": "6.12.122-1",
}

# Packages a kernel remediation is allowed to install. Only explicit, signed
# distro kernel image/header packages; never an arbitrary apt package name.
ALLOWED_KERNEL_PACKAGES = frozenset({
    "linux-image-amd64",
    "linux-headers-amd64",
    "linux-image-cloud-amd64",
    "linux-headers-cloud-amd64",
})

MITIGATION_PATH = "/etc/modprobe.d/dirtywrap.conf"
MITIGATION_LINE = "install tls /bin/false"

KERNEL_ACTION_TYPES = frozenset({
    "TLS_MITIGATE",
    "KERNEL_INSTALL",
    "HOST_REBOOT",
    "KERNEL_VERIFY",
    "KERNEL_ROLLBACK",
    "MITIGATION_REMOVE",
    "KERNEL_EXCEPTION",
})

# Actions that mutate the host or its remediation ledger.
KERNEL_MUTATING_ACTIONS = frozenset({
    "TLS_MITIGATE", "KERNEL_INSTALL", "HOST_REBOOT", "KERNEL_ROLLBACK",
    "MITIGATION_REMOVE", "KERNEL_EXCEPTION",
})

# Mutating actions that take a per-host exclusion lock and honour the change window.
# KERNEL_EXCEPTION only writes the local ledger and never touches a host.
KERNEL_HOST_LOCK_ACTIONS = frozenset({
    "TLS_MITIGATE", "KERNEL_INSTALL", "HOST_REBOOT", "KERNEL_ROLLBACK", "MITIGATION_REMOVE",
})

RISK_ORDER = {"P0": 0, "P1": 1, "P2": 2, "NONE": 3}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _canonical(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _order(ch: str) -> int:
    if ch == "~":
        return -1
    if ch.isdigit():
        return 0
    if ch.isalpha():
        return ord(ch)
    return ord(ch) + 256


def _verrevcmp(a: str, b: str) -> int:
    """dpkg version fragment comparison (upstream or revision)."""
    i = j = 0
    na, nb = len(a), len(b)
    while i < na or j < nb:
        while (i < na and not a[i].isdigit()) or (j < nb and not b[j].isdigit()):
            ac = _order(a[i]) if i < na and not a[i].isdigit() else 0
            bc = _order(b[j]) if j < nb and not b[j].isdigit() else 0
            if ac != bc:
                return -1 if ac < bc else 1
            i += 1
            j += 1
        while i < na and a[i] == "0":
            i += 1
        while j < nb and b[j] == "0":
            j += 1
        i2, j2 = i, j
        while i2 < na and a[i2].isdigit():
            i2 += 1
        while j2 < nb and b[j2].isdigit():
            j2 += 1
        sa, sb = a[i:i2], b[j:j2]
        if len(sa) != len(sb):
            return -1 if len(sa) < len(sb) else 1
        if sa != sb:
            return -1 if sa < sb else 1
        i, j = i2, j2
    return 0


def _split_debian_version(value: str) -> tuple[int, str, str]:
    value = str(value or "").strip()
    epoch = 0
    if ":" in value:
        ep, value = value.split(":", 1)
        if ep.isdigit():
            epoch = int(ep)
        else:
            value = ep + ":" + value
    if "-" in value:
        upstream, revision = value.rsplit("-", 1)
    else:
        upstream, revision = value, ""
    return epoch, upstream, revision


def compare_debian_versions(left: str, right: str) -> int:
    """Return -1/0/1 using Debian version ordering."""
    le, lu, lr = _split_debian_version(left)
    re_, ru, rr = _split_debian_version(right)
    if le != re_:
        return -1 if le < re_ else 1
    up = _verrevcmp(lu, ru)
    if up:
        return up
    return _verrevcmp(lr, rr)


def version_at_least(candidate: str | None, threshold: str | None) -> bool:
    if not candidate or not threshold:
        return False
    return compare_debian_versions(candidate, threshold) >= 0


def parse_os_release(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        result[key.strip()] = value
    return result


def parse_proc_version(text: str) -> dict[str, str]:
    """Extract the Debian source version from /proc/version when present."""
    raw = (text or "").strip()
    info = {"raw": raw, "source_version": "", "builder": ""}
    m = re.search(r"\bDebian\s+(\d[^\s()]*)\s*\(([^)]+)\)", raw)
    if m:
        info["source_version"] = m.group(1).strip()
        info["builder"] = m.group(2).strip()
        return info
    m = re.search(r"\bDebian\s+(\d[^\s()]*)", raw)
    if m:
        info["source_version"] = m.group(1).strip()
        return info
    m = re.search(r"\b((?:\d+\.){2,}\d+(?:-[^\s]+)?)", raw)
    if m:
        info["source_version"] = m.group(1)
    return info


def parse_proc_modules(text: str) -> dict[str, dict[str, Any]]:
    modules: dict[str, dict[str, Any]] = {}
    for raw in (text or "").splitlines():
        parts = raw.split()
        if len(parts) < 3:
            continue
        try:
            size = int(parts[1])
            refcount = int(parts[2])
        except ValueError:
            continue
        modules[parts[0]] = {"size": size, "refcount": refcount, "used_by": parts[3] if len(parts) > 3 and parts[3] != "-" else "", "raw": raw}
    return modules


def parse_dpkg_query(text: str) -> dict[str, dict[str, str]]:
    packages: dict[str, dict[str, str]] = {}
    for raw in (text or "").splitlines():
        parts = raw.split("\t")
        if len(parts) < 3:
            parts = raw.split(None, 2)
        if len(parts) < 3:
            continue
        name, version, status = parts[0].strip(), parts[1].strip(), parts[2].strip()
        if not name:
            continue
        packages[name] = {"version": version, "status": status, "installed": status.endswith(" installed") or status == "install ok installed"}
    return packages


def parse_apt_policy(text: str) -> dict[str, dict[str, str]]:
    """Parse `apt-cache policy <pkg>` output into {pkg: {installed, candidate}}."""
    result: dict[str, dict[str, str]] = {}
    current: str | None = None
    for raw in (text or "").splitlines():
        if not raw.strip():
            continue
        if not raw[0].isspace() and raw.rstrip().endswith(":"):
            current = raw.strip()[:-1]
            result.setdefault(current, {"installed": "", "candidate": ""})
            continue
        if current is None:
            continue
        m = re.match(r"\s*(Installed|Candidate):\s*(.*)$", raw)
        if m:
            value = m.group(2).strip()
            result[current][m.group(1).lower()] = "" if value == "(none)" else value
    return result


def parse_assessment_sections(text: str) -> dict[str, str]:
    """Split the @@SECTION style output produced by build_evidence_command."""
    sections: dict[str, str] = {}
    current: str | None = None
    buf: list[str] = []
    for raw in (text or "").splitlines():
        if raw.startswith("@@FILE ") or raw.startswith("@@"):
            if current is not None:
                sections[current] = "\n".join(buf)
            current = raw[2:].strip()
            buf = []
        elif current is not None:
            buf.append(raw)
    if current is not None:
        sections[current] = "\n".join(buf)
    return sections


def build_evidence_command() -> str:
    """Read-only evidence collection command (no state change on the host)."""
    return (
        "echo @@FILE /etc/os-release; cat /etc/os-release 2>&1; "
        "echo @@FILE /proc/sys/kernel/osrelease; cat /proc/sys/kernel/osrelease 2>&1; "
        "echo @@FILE /proc/version; cat /proc/version 2>&1; "
        "echo @@FILE /proc/modules; cat /proc/modules 2>&1; "
        "echo @@FILE /etc/modprobe.d/dirtywrap.conf; "
        "if [ -e /etc/modprobe.d/dirtywrap.conf ]; then cat /etc/modprobe.d/dirtywrap.conf; else echo @@MISSING; fi; "
        "echo @@DPKG; LC_ALL=C dpkg-query -W -f='${Package}\t${Version}\t${Status}\n' 2>/dev/null | grep -E '^linux-(image|headers)' || true; "
        "echo @@APT; LC_ALL=C apt-cache policy linux-image-amd64 linux-image-cloud-amd64 2>/dev/null | grep -E '^[^ ]|Installed:|Candidate:' || true; "
        "echo @@BOOT; ls /boot 2>/dev/null | grep -E 'vmlinuz|config-' || true"
    )


def running_kernel_package(release: str) -> str:
    """linux-image-amd64 running 6.1.0-39-amd64 is packaged as linux-image-6.1.0-39-amd64."""
    rel = str(release or "").strip()
    if rel.startswith("linux-image-"):
        return rel
    return f"linux-image-{rel}" if rel else ""


@dataclass
class Assessment:
    server: str
    distro: str = ""
    release_codename: str = ""
    arch: str = ""
    running_kernel: str = ""
    running_package: str = ""
    running_source_version: str = ""
    fixed_version: str = ""
    status: str = "UNKNOWN"
    risk: str = "P1"
    tls_loaded: bool = False
    tls_refcount: int = 0
    mitigation_present: bool = False
    mitigation_effective: bool = False
    installed_kernel_packages: list[dict[str, Any]] = field(default_factory=list)
    patched_kernel_installed: bool = False
    candidate_version: str = ""
    exception_status: str = ""
    exception: dict[str, Any] | None = None
    requires_action: bool = True
    errors: list[str] = field(default_factory=list)
    evidence_digest: str = ""
    assessed_at: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "server": self.server,
            "cve_id": CVE_ID,
            "distro": self.distro,
            "release_codename": self.release_codename,
            "arch": self.arch,
            "running_kernel": self.running_kernel,
            "running_package": self.running_package,
            "running_source_version": self.running_source_version,
            "fixed_version": self.fixed_version,
            "status": self.status,
            "risk": self.risk,
            "tls_loaded": self.tls_loaded,
            "tls_refcount": self.tls_refcount,
            "mitigation_present": self.mitigation_present,
            "mitigation_effective": self.mitigation_effective,
            "installed_kernel_packages": self.installed_kernel_packages,
            "patched_kernel_installed": self.patched_kernel_installed,
            "candidate_version": self.candidate_version,
            "exception_status": self.exception_status,
            "exception": self.exception,
            "requires_action": self.requires_action,
            "errors": self.errors,
            "evidence_digest": self.evidence_digest,
            "assessed_at": self.assessed_at,
        }


def _mitigation_ok(text: str, missing: bool) -> tuple[bool, bool]:
    """Return (present, effective). `install tls /bin/false` is the only accepted rule."""
    if missing:
        return False, False
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip() and not ln.strip().startswith("#")]
    present = bool(lines)
    effective = any(re.fullmatch(r"install\s+tls\s+/bin/false", ln) for ln in lines)
    return present, effective


def assess_from_sections(section_text: str, *, server: str = "", production: bool = False) -> Assessment:
    sections = parse_assessment_sections(section_text)
    osrel = parse_os_release(sections.get("FILE /etc/os-release", ""))
    release = (sections.get("FILE /proc/sys/kernel/osrelease", "") or "").strip().splitlines()
    running_kernel = release[0].strip() if release else ""
    procver = parse_proc_version(sections.get("FILE /proc/version", ""))
    modules = parse_proc_modules(sections.get("FILE /proc/modules", ""))
    dpkg = parse_dpkg_query(sections.get("DPKG", ""))
    apt = parse_apt_policy(sections.get("APT", ""))
    mitigation_raw = sections.get("FILE /etc/modprobe.d/dirtywrap.conf", "")
    present, effective = _mitigation_ok(mitigation_raw, "@@MISSING" in mitigation_raw)

    a = Assessment(server=server)
    a.distro = osrel.get("PRETTY_NAME") or osrel.get("NAME") or ""
    a.release_codename = (osrel.get("VERSION_CODENAME") or "").lower()
    a.arch = osrel.get("ARCHITECTURE") or osrel.get("DEB_HOST_ARCH") or ""
    a.running_kernel = running_kernel
    a.running_package = running_kernel_package(running_kernel)
    a.fixed_version = FIXED_SOURCE_VERSIONS.get(a.release_codename, "")
    tls = modules.get("tls")
    a.tls_loaded = tls is not None
    a.tls_refcount = int(tls["refcount"]) if tls else 0
    a.mitigation_present = present
    a.mitigation_effective = effective
    a.assessed_at = _utcnow().isoformat() + "Z"

    installed = []
    for name, meta in sorted(dpkg.items()):
        if name.startswith("linux-image-") and meta.get("installed") and not name.endswith("-dbg"):
            installed.append({"package": name, "version": meta.get("version", "")})
    a.installed_kernel_packages = installed

    running_pkg_meta = dpkg.get(a.running_package)
    running_src = (running_pkg_meta or {}).get("version") or procver.get("source_version", "")
    a.running_source_version = running_src or ""

    candidate = ""
    for meta in (dpkg.get("linux-image-amd64"), dpkg.get("linux-image-cloud-amd64")):
        if meta and meta.get("version"):
            candidate = candidate or meta["version"]
    # Candidate from apt policy only matters as informational: installing a moving
    # meta package can never prove the fixed version by itself.
    for pkg in ("linux-image-amd64", "linux-image-cloud-amd64"):
        pol = apt.get(pkg) or {}
        m = re.match(r"^\d+\.\d+\.\d+-\d+-amd64$", str(pol.get("candidate") or ""))
        if m:
            # apt reports the image ABI package version (6.1.0-39-amd64 is not a version);
            # keep informational candidate version as reported.
            candidate = candidate or pol.get("candidate", "")
    a.candidate_version = candidate

    fixed = a.fixed_version
    if not running_kernel or not fixed or not running_src:
        a.status = "UNKNOWN"
        if not fixed:
            a.errors.append(f"unsupported or unknown Debian release: {a.release_codename or a.distro or '?'}")
        if not running_src:
            a.errors.append("running kernel source version could not be determined")
    elif version_at_least(running_src, fixed):
        a.status = "FIXED_RUNNING"
    else:
        a.patched_kernel_installed = any(version_at_least(item["version"], fixed) for item in installed)
        a.status = "PATCHED_INSTALLED" if a.patched_kernel_installed else "VULNERABLE"

    if a.status == "FIXED_RUNNING":
        a.risk = "NONE"
    elif a.tls_loaded:
        a.risk = "P0"
    elif production or a.status == "UNKNOWN":
        a.risk = "P1"
    else:
        a.risk = "P2"
    a.requires_action = a.status != "FIXED_RUNNING"
    a.evidence_digest = hashlib.sha256(_canonical({
        "running_kernel": a.running_kernel,
        "running_source_version": a.running_source_version,
        "fixed_version": a.fixed_version,
        "tls_loaded": a.tls_loaded,
        "tls_refcount": a.tls_refcount,
        "mitigation_effective": a.mitigation_effective,
        "installed": installed,
    }).encode()).hexdigest()
    a.raw = {k: v for k, v in sections.items()}
    return a


def production_server_names(db) -> set[str]:
    from app.db.models import SystemEnvironment
    from app.domain.environments import is_prod_environment
    names: set[str] = set()
    try:
        rows = db.query(SystemEnvironment).all()
    except Exception:
        return names
    for row in rows:
        if str(getattr(row, "category", "") or "").lower() == "prod" or is_prod_environment(getattr(row, "name", "")):
            for srv in (row.servers or []):
                # SystemEnvironment.servers may hold either plain names or {'id': ...}
                # / {'name': ...} dicts; dict entries must not be stringified verbatim.
                if isinstance(srv, dict):
                    for key in ("id", "name", "host"):
                        value = str(srv.get(key) or "").strip()
                        if value:
                            names.add(value)
                elif srv:
                    names.add(str(srv))
    # Map server ids referenced by production environments to asset names.
    try:
        from app.db.models import Server
        for asset in db.query(Server).all():
            if asset.id in names and asset.name:
                names.add(str(asset.name))
    except Exception:
        pass
    return names


def expire_kernel_exceptions(db) -> int:
    """Move due ACTIVE exceptions to EXPIRED. Vulnerable hosts then require action again."""
    from app.db.models import KernelException
    now = _utcnow()
    rows = db.query(KernelException).filter(
        KernelException.status == "ACTIVE", KernelException.due_at != None  # noqa: E711
    ).all()
    count = 0
    for row in rows:
        if row.due_at and row.due_at < now:
            row.status = "EXPIRED"
            row.updated_at = now
            count += 1
    if count:
        db.commit()
    return count


def active_exception_for(db, server: str) -> dict[str, Any] | None:
    from app.db.models import KernelException
    expire_kernel_exceptions(db)
    row = (
        db.query(KernelException)
        .filter(KernelException.server_name == server, KernelException.cve_id == CVE_ID, KernelException.status == "ACTIVE")
        .order_by(KernelException.created_at.desc())
        .first()
    )
    if not row:
        return None
    return {
        "id": row.id, "server_name": row.server_name, "cve_id": row.cve_id, "owner": row.owner,
        "approved_by": row.approved_by, "due_at": row.due_at.isoformat() if row.due_at else None,
        "compensating_control": row.compensating_control, "reason": row.reason, "status": row.status,
    }


def apply_exception(db, assessment: Assessment) -> Assessment:
    if not db or not assessment.server:
        return assessment
    exc = active_exception_for(db, assessment.server)
    if exc:
        assessment.exception_status = "ACTIVE"
        assessment.exception = exc
        if assessment.status != "FIXED_RUNNING":
            assessment.requires_action = False
    return assessment


def assess_server_rows(db, server_names: list[str] | None = None, *, include_disabled: bool = False, connect=None, timeout: int = 30) -> list[dict[str, Any]]:
    """Assess servers through OPS SSH. Read-only on remote hosts; writes nothing."""
    from app.maintenance.server_assets import list_server_assets
    from app.services.tool_adapters.server_tools import _connect
    connect = connect or _connect
    names: list[str] = []
    if server_names:
        names = [str(n) for n in server_names if str(n or "").strip()]
    else:
        for item in list_server_assets(db):
            name = item.get("name") or item.get("host")
            enabled = item.get("enabled", True)
            if not name:
                continue
            if not include_disabled and enabled is False:
                continue
            if str(item.get("status") or "").lower() in {"disabled", "offline"} and not include_disabled:
                if str(item.get("status") or "").lower() == "disabled":
                    continue
            names.append(str(name))
    prod = production_server_names(db) if db is not None else set()
    results: list[dict[str, Any]] = []
    for name in names:
        try:
            ssh, _srv = connect(name)
            try:
                code, out, err = ssh.exec(build_evidence_command(), timeout=timeout)
            finally:
                try:
                    ssh.close()
                except Exception:
                    pass
            if code != 0 and "@@FILE" not in (out or ""):
                item = Assessment(server=name, status="UNKNOWN", risk="P1", errors=[f"evidence command failed: exit={code} {str(err or '')[:200]}".strip()])
                item.assessed_at = _utcnow().isoformat() + "Z"
                item.to_dict()
                results.append(apply_exception(db, item).to_dict())
                continue
            assessment = assess_from_sections(out or "", server=name, production=name in prod)
            results.append(apply_exception(db, assessment).to_dict())
        except Exception as exc:
            item = Assessment(server=name, status="UNKNOWN", risk="P1", errors=[f"{type(exc).__name__}: {exc}"])
            item.assessed_at = _utcnow().isoformat() + "Z"
            results.append(apply_exception(db, item).to_dict())
    return results


def summarize_assessments(items: list[dict[str, Any]]) -> dict[str, Any]:
    summary = {"total": len(items), "by_status": {}, "by_risk": {}, "requires_action": 0, "exceptions_active": 0}
    for item in items:
        summary["by_status"][item.get("status", "UNKNOWN")] = summary["by_status"].get(item.get("status", "UNKNOWN"), 0) + 1
        risk = item.get("risk", "P1")
        summary["by_risk"][risk] = summary["by_risk"].get(risk, 0) + 1
        if item.get("requires_action"):
            summary["requires_action"] += 1
        if item.get("exception_status") == "ACTIVE":
            summary["exceptions_active"] += 1
    return summary


def risk_sorted(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(items, key=lambda it: (RISK_ORDER.get(str(it.get("risk")), 9), str(it.get("server") or "")))
