"""Controlled, human-approved Dirty Wrap remediation actions.

All host mutation lives here behind explicit action types. Generic
``ops.exec_remote`` allowlist/deny rules stay unchanged; these actions are only
reachable through the approval/execution-plan path after independent approval.
"""
from __future__ import annotations

import json
import re
import shlex
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from app.services.kernel_security import (
    ALLOWED_KERNEL_PACKAGES,
    CVE_ID,
    FIXED_SOURCE_VERSIONS,
    KERNEL_ACTION_TYPES,
    KERNEL_HOST_LOCK_ACTIONS,
    MITIGATION_LINE,
    MITIGATION_PATH,
    Assessment,
    assess_from_sections,
    build_evidence_command,
    compare_debian_versions,
    parse_dpkg_query,
    version_at_least,
)

REBOOT_POLL_SECONDS = 10.0
REBOOT_TIMEOUT_SECONDS = 600.0
DISK_ROOT_MIN_BYTES = 2 * 1024 ** 3
DISK_BOOT_MIN_BYTES = 512 * 1024 ** 2
WINDOW_MAX_SECONDS = 12 * 3600
_sleep = time.sleep
_monotonic = time.monotonic


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _require(cond: bool, message: str) -> None:
    if not cond:
        raise ValueError(message)


def _freeze_window(params: dict, frozen: dict, now: datetime) -> None:
    """Optional maintenance window; both bounds must be present and ISO-8601."""
    not_before = str(params.get("not_before") or "").strip()
    not_after = str(params.get("not_after") or "").strip()
    if not not_before and not not_after:
        return
    _require(bool(not_before and not_after), "not_before 与 not_after 必须成对提供")
    try:
        start = _parse_iso(not_before)
        end = _parse_iso(not_after)
    except ValueError:
        raise ValueError("not_before/not_after 必须是 ISO-8601 时间")
    _require(start is not None and end is not None, "not_before/not_after 必须是 ISO-8601 时间")
    _require(end > start, "not_after 必须晚于 not_before")
    _require((end - start).total_seconds() <= WINDOW_MAX_SECONDS, "维护窗口不得超过 12 小时")
    _require(end > now, "维护窗口已过期")
    frozen["not_before"] = start.isoformat() + "Z"
    frozen["not_after"] = end.isoformat() + "Z"


def _window_violation(params: dict, now: datetime | None = None) -> dict | None:
    """Return a failure detail when the frozen maintenance window is not open now."""
    if not params.get("not_before") and not params.get("not_after"):
        return None
    now = now or _utcnow()
    start = _parse_iso(params.get("not_before"))
    end = _parse_iso(params.get("not_after"))
    if start is None or end is None:
        return {"status": "WINDOW_CLOSED", "message": "maintenance window is malformed"}
    if not (start <= now <= end):
        return {"status": "WINDOW_CLOSED", "message": "maintenance window is not open",
                "not_before": params.get("not_before"), "not_after": params.get("not_after"),
                "now": now.isoformat() + "Z"}
    return None


# ── prepare-time validation / freezing ───────────────────────────────────────
def normalize_kernel_parameters(action_type: str, parameters: dict | None, targets: list[str], *, now: datetime | None = None) -> dict:
    """Validate and freeze action parameters. Raises ValueError on any doubt."""
    action_type = str(action_type or "").strip().upper()
    _require(action_type in KERNEL_ACTION_TYPES, f"unsupported kernel action: {action_type}")
    params = dict(parameters or {})
    targets = [str(t) for t in (targets or []) if str(t or "").strip()]
    _require(bool(targets), "targets 不能为空")
    _require(len(targets) == len(set(targets)), "targets 含重复服务器")
    now = now or _utcnow()
    if getattr(now, "tzinfo", None) is not None:
        now = now.astimezone(timezone.utc).replace(tzinfo=None)
    frozen: dict[str, Any] = {"cve_id": str(params.get("cve_id") or CVE_ID).strip().upper()}
    _require(frozen["cve_id"] == CVE_ID, f"only {CVE_ID} is supported by this action")

    if action_type == "TLS_MITIGATE":
        frozen["unload_if_unused"] = bool(params.get("unload_if_unused", True))
        _freeze_window(params, frozen, now)
    elif action_type == "KERNEL_INSTALL":
        packages = params.get("packages") or ["linux-image-amd64"]
        _require(isinstance(packages, list) and packages, "packages 必须是非空数组")
        cleaned: list[str] = []
        for p in packages:
            p = str(p or "").strip()
            _require(p in ALLOWED_KERNEL_PACKAGES, f"kernel package not allowed: {p}")
            if p not in cleaned:
                cleaned.append(p)
        frozen["packages"] = cleaned
        frozen["allow_dkms_rebuild"] = bool(params.get("allow_dkms_rebuild", False))
        _freeze_window(params, frozen, now)
    elif action_type == "HOST_REBOOT":
        _require(len(targets) == 1, "HOST_REBOOT 仅允许单台主机")
        frozen["reboot_timeout_seconds"] = int(params.get("reboot_timeout_seconds") or REBOOT_TIMEOUT_SECONDS)
        _require(60 <= frozen["reboot_timeout_seconds"] <= 1800, "reboot_timeout_seconds must be 60..1800")
        drain = str(params.get("drain_confirmed_by") or "").strip()
        _require(bool(drain), "HOST_REBOOT 必须提供 drain_confirmed_by（确认已摘流/停新请求的责任人）")
        frozen["drain_confirmed_by"] = drain
        _freeze_window(params, frozen, now)
    elif action_type == "KERNEL_VERIFY":
        frozen["require_mitigation"] = bool(params.get("require_mitigation", False))
        frozen["old_kernel"] = str(params.get("old_kernel") or "").strip()
    elif action_type == "KERNEL_ROLLBACK":
        _require(len(targets) == 1, "KERNEL_ROLLBACK 仅允许单台主机")
        frozen["reboot_timeout_seconds"] = int(params.get("reboot_timeout_seconds") or REBOOT_TIMEOUT_SECONDS)
        _require(60 <= frozen["reboot_timeout_seconds"] <= 1800, "reboot_timeout_seconds must be 60..1800")
        frozen["old_kernel"] = str(params.get("old_kernel") or "").strip()
        drain = str(params.get("drain_confirmed_by") or "").strip()
        _require(bool(drain), "KERNEL_ROLLBACK 必须提供 drain_confirmed_by（确认已摘流/停新请求的责任人）")
        frozen["drain_confirmed_by"] = drain
        _freeze_window(params, frozen, now)
    elif action_type == "MITIGATION_REMOVE":
        _freeze_window(params, frozen, now)
    elif action_type == "KERNEL_EXCEPTION":
        _require(len(targets) == 1, "KERNEL_EXCEPTION 仅允许单台主机")
        owner = str(params.get("owner") or "").strip()
        control = str(params.get("compensating_control") or "").strip()
        reason = str(params.get("reason") or "").strip()
        _require(bool(owner), "owner 不能为空")
        _require(bool(control), "compensating_control 不能为空")
        _require(bool(reason), "reason 不能为空")
        try:
            due = _parse_iso(params.get("due_at"))
        except ValueError:
            due = None
        _require(due is not None, "due_at must be an ISO-8601 timestamp")
        _require(due > now, "due_at must be in the future")
        _require(due <= now + __import__("datetime").timedelta(days=180), "due_at must be within 180 days")
        frozen.update({"owner": owner, "compensating_control": control, "reason": reason, "due_at": due.isoformat() + "Z"})
    frozen["targets"] = targets
    return frozen


def assert_independent_kernel_approval(approval) -> None:
    """Kernel changes may never be self-approved or covered by temporary grants."""
    if str(getattr(approval, "action_type", "") or "").upper() not in KERNEL_ACTION_TYPES:
        return
    if getattr(approval, "temporary_grant_id", None):
        raise PermissionError("kernel changes cannot use temporary self-approval grants")
    requested = str(getattr(approval, "requested_by", "") or "")
    approved = str(getattr(approval, "approved_by", "") or "")
    if not approved or approved == requested:
        raise PermissionError("kernel changes require an independent approver (requester cannot self-approve)")


def assert_independent_kernel_plan(plan) -> None:
    if not any(str(s.action_type or "").upper() in KERNEL_ACTION_TYPES for s in (plan.steps or [])):
        return
    if getattr(plan, "temporary_grant_id", None):
        raise PermissionError("kernel changes cannot use temporary self-approval grants")
    requested = str(getattr(plan, "requested_by", "") or "")
    approved = str(getattr(plan, "approved_by", "") or "")
    if not approved or approved == requested:
        raise PermissionError("kernel changes require an independent approver (requester cannot self-approve)")


# ── GRUB boot-entry resolution (no index guessing) ───────────────────────────
_MENU_RE = re.compile(r'menuentry\b[^"\']*(["\'])(.*?)\1')
_SUBMENU_RE = re.compile(r'submenu\b[^"\']*(["\'])(.*?)\1')


def parse_grub_entries(text: str) -> list[dict[str, str]]:
    """Return [{"index": "1>0", "title": "...", "kernel": "6.1.0-39-amd64"}]."""
    entries: list[dict[str, str]] = []
    stack: list[int] = []
    counters: dict[int, int] = {0: 0}
    for raw in (text or "").splitlines():
        stripped = raw.strip()
        depth = len(stack)
        m = _SUBMENU_RE.match(stripped)
        if m and stripped.endswith("{"):
            idx = counters.get(depth, 0)
            counters[depth] = idx + 1
            stack.append(idx)
            counters[len(stack)] = 0
            continue
        m = _MENU_RE.match(stripped)
        if m and stripped.endswith("{"):
            idx = counters.get(depth, 0)
            counters[depth] = idx + 1
            path = ">".join(str(i) for i in (stack + [idx]))
            entries.append({"index": path, "title": m.group(2), "kernel": ""})
            continue
        if stripped == "}" and stack:
            stack.pop()
            continue
        if stripped.startswith("linux") and entries and not entries[-1]["kernel"]:
            parts = stripped.split()
            for part in parts:
                base = part.rsplit("/", 1)[-1]
                if base.startswith("vmlinuz-"):
                    entries[-1]["kernel"] = base[len("vmlinuz-"):]
                    break
    return entries


def _pick_boot_entry(entries: list[dict[str, str]], kernel: str) -> dict[str, str] | None:
    matches = [e for e in entries if e.get("kernel") == kernel]
    if len(matches) == 1:
        return matches[0]
    extra = [e for e in entries if kernel and kernel in str(e.get("title") or "")]
    if len(extra) == 1:
        return extra[0]
    return None


# ── remote helpers ──────────────────────────────────────────────────────────
def _read_assessment(ssh, server: str) -> Assessment:
    code, out, err = ssh.exec(build_evidence_command(), timeout=30)
    if code != 0 and "@@FILE" not in (out or ""):
        raise RuntimeError(f"evidence command failed: exit={code} {str(err or '')[:200]}")
    return assess_from_sections(out or "", server=server)


def _grub_cfg(ssh) -> str:
    code, out, _err = ssh.exec("cat /boot/grub/grub.cfg 2>/dev/null || true", timeout=30)
    return out or ""


def _upsert_baseline(db, server: str, a: Assessment, ssh) -> Any:
    from app.db.models import KernelBaseline
    if db is None:
        return None
    row = db.query(KernelBaseline).filter(KernelBaseline.server_name == server, KernelBaseline.cve_id == CVE_ID).first()
    if row is not None:
        return row
    _code, cfg_raw, _ = ssh.exec(f"if [ -e {MITIGATION_PATH} ]; then cat {MITIGATION_PATH}; else echo @@MISSING; fi", timeout=30)
    present = "@@MISSING" not in (cfg_raw or "")
    entries = parse_grub_entries(_grub_cfg(ssh))
    entry = _pick_boot_entry(entries, a.running_kernel) if a.running_kernel else None
    row = KernelBaseline(
        server_name=server, cve_id=CVE_ID, old_kernel=a.running_kernel,
        old_source_version=a.running_source_version, fixed_version=a.fixed_version,
        config_present=present, config_content=(cfg_raw or "") if present else "",
        installed_packages=a.installed_kernel_packages,
        old_boot_entry=(entry or {}).get("title") or "",
        old_boot_index=(entry or {}).get("index") or "",
        created_at=_utcnow(), updated_at=_utcnow(),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _record_event(db, server: str, action_type: str, status: str, *, approval_id=None, plan_id=None, step_key=None, operator="", detail=None) -> None:
    if db is None:
        return
    from app.db.models import KernelRemediationEvent
    db.add(KernelRemediationEvent(
        server_name=server, cve_id=CVE_ID, action_type=action_type, status=status,
        approval_id=approval_id, plan_id=plan_id, step_key=step_key, operator=operator,
        detail=detail or {}, created_at=_utcnow(),
    ))
    db.commit()


# ── per-host mutex / maintenance window ─────────────────────────────────────
def _lock_ttl_seconds(action_type: str, params: dict) -> float:
    if action_type in {"HOST_REBOOT", "KERNEL_ROLLBACK"}:
        return float(params.get("reboot_timeout_seconds") or REBOOT_TIMEOUT_SECONDS) + 1200.0
    return 1800.0


def _acquire_host_lock(db, server: str, action_type: str, params: dict, *, approval_id=None, plan_id=None) -> str | None:
    """Take the exclusive per-host kernel-change lock; stale locks expire by TTL."""
    if db is None:
        return None
    from app.db.models import KernelHostLock
    from sqlalchemy.exc import IntegrityError
    now = _utcnow()
    expires = now + timedelta(seconds=_lock_ttl_seconds(action_type, params))
    holder = f"{action_type}:{approval_id or plan_id or 'direct'}:{uuid.uuid4().hex[:12]}"
    row = db.query(KernelHostLock).filter(KernelHostLock.server_name == server).first()
    if row is not None:
        if row.expires_at and row.expires_at > now:
            raise _ActionFailure(f"host {server} already has an active kernel operation lock", {
                "status": "HOST_LOCKED", "server": server, "holder": row.holder,
                "holder_action": row.action_type, "holder_approval_id": row.approval_id,
                "holder_plan_id": row.plan_id, "locked_until": row.expires_at.isoformat() + "Z",
            })
        row.holder = holder
        row.action_type = action_type
        row.approval_id = approval_id
        row.plan_id = plan_id
        row.acquired_at = now
        row.expires_at = expires
        row.updated_at = now
        db.commit()
        return holder
    db.add(KernelHostLock(server_name=server, holder=holder, action_type=action_type, approval_id=approval_id,
                          plan_id=plan_id, acquired_at=now, expires_at=expires, updated_at=now))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        row = db.query(KernelHostLock).filter(KernelHostLock.server_name == server).first()
        raise _ActionFailure(f"host {server} already has an active kernel operation lock", {
            "status": "HOST_LOCKED", "server": server,
            "holder": getattr(row, "holder", ""), "locked_until": (row.expires_at.isoformat() + "Z") if row is not None and row.expires_at else "",
        })
    return holder


def _release_host_lock(db, server: str, holder: str | None) -> None:
    if db is None or not holder:
        return
    from app.db.models import KernelHostLock
    row = db.query(KernelHostLock).filter(KernelHostLock.server_name == server).first()
    if row is not None and row.holder == holder:
        db.delete(row)
        db.commit()


def _mitigation_effective(ssh) -> bool:
    code, out, _ = ssh.exec(f"grep -qxF '{MITIGATION_LINE}' {MITIGATION_PATH} 2>/dev/null && echo OK || echo MISSING", timeout=30)
    return "OK" in (out or "")


def _apply_mitigation(ssh, unload_if_unused: bool = True) -> dict[str, Any]:
    """Install the modprobe install-block rule; never force-unload in-use tls."""
    already = _mitigation_effective(ssh)
    if not already:
        cmd = (
            "install -d -m 0755 /etc/modprobe.d && "
            f"(grep -qxF '{MITIGATION_LINE}' {MITIGATION_PATH} 2>/dev/null || printf '%s\\n' '{MITIGATION_LINE}' >> {MITIGATION_PATH}) && "
            f"chmod 0644 {MITIGATION_PATH} && grep -qxF '{MITIGATION_LINE}' {MITIGATION_PATH}"
        )
        code, out, err = ssh.exec(cmd, timeout=60)
        if code != 0 or not _mitigation_effective(ssh):
            raise RuntimeError(f"failed to install tls mitigation rule: exit={code} {str(err or out or '')[:300]}")
    _c, mods_raw, _ = ssh.exec("cat /proc/modules", timeout=30)
    tls_line = next((ln for ln in (mods_raw or "").splitlines() if ln.split()[:1] == ["tls"]), "")
    loaded = bool(tls_line)
    refcount = 0
    if loaded:
        try:
            refcount = int(tls_line.split()[2])
        except Exception:
            refcount = -1
    unloaded = not loaded
    in_use = loaded
    if loaded and refcount == 0 and unload_if_unused:
        code, out, err = ssh.exec("modprobe -r tls 2>/dev/null || rmmod tls", timeout=60)
        _c2, mods_after, _ = ssh.exec("cat /proc/modules", timeout=30)
        unloaded = not any(ln.split()[:1] == ["tls"] for ln in (mods_after or "").splitlines())
        in_use = not unloaded
    status = "MITIGATED" if unloaded else "MITIGATION_PENDING_REBOOT"
    return {"status": status, "changed": not already, "mitigation_effective": True,
            "tls_loaded": loaded, "tls_refcount": refcount, "tls_unloaded": unloaded,
            "requires_reboot": in_use, "unload_skipped": bool(loaded and not unload_if_unused),
            "mitigation_path": MITIGATION_PATH, "mitigation_line": MITIGATION_LINE}


def _installed_fixed(a: Assessment) -> bool:
    return any(version_at_least(item.get("version", ""), a.fixed_version) for item in a.installed_kernel_packages)


# ── install preflight / postcheck ───────────────────────────────────────────
def _preflight_install(ssh) -> dict[str, Any]:
    """Read-only guard before touching apt: disk headroom, apt locks, DKMS modules."""
    failures: list[str] = []
    warnings: list[str] = []
    checks: dict[str, Any] = {}
    code, out, err = ssh.exec("LC_ALL=C df -PB1 / | awk 'NR==2{print $4}'", timeout=30)
    try:
        root_free = int((out or "").strip().splitlines()[-1])
    except Exception:
        root_free = None
    checks["root_free_bytes"] = root_free
    if code != 0 or root_free is None:
        failures.append(f"cannot determine free space on / (exit={code})")
    elif root_free < DISK_ROOT_MIN_BYTES:
        failures.append(f"free space on / is {root_free} bytes, need >= {DISK_ROOT_MIN_BYTES}")
    _code, out, _ = ssh.exec("LC_ALL=C df -PB1 /boot 2>/dev/null | awk 'NR==2{print $4}'", timeout=30)
    boot_free: int | None = None
    try:
        boot_free = int((out or "").strip().splitlines()[-1])
    except Exception:
        boot_free = None
    checks["boot_free_bytes"] = boot_free
    # /boot may live on the root filesystem (no own mount); only a distinct
    # /boot mount is held to the boot-specific threshold.
    _c, out_m, _ = ssh.exec("LC_ALL=C df -PB1 /boot 2>/dev/null | awk 'NR==2{print $6}'", timeout=30)
    boot_mount = (out_m or "").strip().splitlines()[-1] if (out_m or "").strip() else ""
    checks["boot_mount"] = boot_mount
    if boot_mount and boot_mount != "/" and boot_mount.endswith("/boot") and boot_free is not None and boot_free < DISK_BOOT_MIN_BYTES:
        failures.append(f"free space on /boot is {boot_free} bytes, need >= {DISK_BOOT_MIN_BYTES}")
    code, out, _ = ssh.exec("command -v fuser >/dev/null 2>&1 || { echo @@NO_FUSER; exit 0; }; "
                            "for f in /var/lib/dpkg/lock-frontend /var/lib/dpkg/lock /var/cache/apt/archives/lock /var/lib/apt/lists/lock; do "
                            "[ -e \"$f\" ] && fuser \"$f\" >/dev/null 2>&1 && echo \"$f\"; done", timeout=30)
    apt_locks = [ln.strip() for ln in (out or "").splitlines() if ln.strip() and not ln.startswith("@@")]
    checks["apt_locks"] = apt_locks
    if apt_locks:
        failures.append("apt/dpkg lock is held by another process: " + ", ".join(apt_locks))
    elif "@@NO_FUSER" in (out or ""):
        warnings.append("fuser not available; apt lock precheck skipped")
    _code, out, _ = ssh.exec("command -v dkms >/dev/null 2>&1 || { echo @@NO_DKMS; exit 0; }; LC_ALL=C dkms status 2>/dev/null", timeout=30)
    dkms_lines = [ln.strip() for ln in (out or "").splitlines() if ln.strip() and not ln.startswith("@@")]
    checks["dkms_modules"] = dkms_lines
    _c, out, _ = ssh.exec("test -d /var/lib/dkms && ls -1 /var/lib/dkms 2>/dev/null || true", timeout=30)
    dkms_dirs = [ln.strip() for ln in (out or "").splitlines() if ln.strip()]
    checks["dkms_registered"] = bool(dkms_lines or dkms_dirs)
    checks["warnings"] = warnings
    return {"failures": failures, "checks": checks, "dkms_present": bool(dkms_lines or dkms_dirs)}


def _initramfs_check(ssh, a: Assessment) -> dict[str, Any]:
    """Every fixed linux-image installed must have a matching initrd in /boot."""
    abis: list[str] = []
    for item in a.installed_kernel_packages:
        if version_at_least(item.get("version", ""), a.fixed_version):
            abi = str(item.get("package") or "").removeprefix("linux-image-")
            if abi.endswith("-amd64") and abi not in abis:
                abis.append(abi)
    if not abis:
        return {"ok": False, "abis": [], "missing": [], "message": "no fixed linux-image package found"}
    missing: list[str] = []
    for abi in abis:
        code, _out, _err = ssh.exec(f"test -s /boot/initrd.img-{shlex.quote(abi)} && echo OK || echo MISSING", timeout=30)
        if code != 0:
            missing.append(abi)
    return {"ok": not missing, "abis": abis, "missing": missing}


def _execute_install(ssh, server: str, a: Assessment, params: dict, db, operator: str) -> dict[str, Any]:
    if a.running_source_version and a.fixed_version and version_at_least(a.running_source_version, a.fixed_version):
        return {"status": "FIXED_RUNNING", "changed": False, "requires_reboot": False}
    _require(bool(a.fixed_version), f"unsupported or unknown Debian release: {a.release_codename or '?'}")
    packages = list(params.get("packages") or ["linux-image-amd64"])
    _require(all(p in ALLOWED_KERNEL_PACKAGES for p in packages), "kernel package not allowed")
    if _installed_fixed(a):
        return {"status": "PATCHED_INSTALLED", "changed": False, "requires_reboot": True,
                "fixed_version": a.fixed_version, "message": "fixed kernel package already installed; reboot still required"}
    pre = _preflight_install(ssh)
    if pre["dkms_present"] and not params.get("allow_dkms_rebuild", False):
        pre["failures"].append("DKMS modules are registered; kernel upgrade may need out-of-tree rebuild (set allow_dkms_rebuild=true after maintaining them)")
    if pre["failures"]:
        raise _ActionFailure("install preflight failed: " + "; ".join(pre["failures"]), {
            "status": "PRECHECK_FAILED", "changed": False, "failures": pre["failures"], "checks": pre["checks"],
            "message": "install preflight failed; no apt change was attempted",
        })
    code, out, err = ssh.exec("DEBIAN_FRONTEND=noninteractive apt-get update -qq", timeout=300)
    _require(code == 0, f"apt-get update failed: exit={code} {str(err or out or '')[:300]}")
    pkgs_q = " ".join(shlex.quote(p) for p in packages)
    meta = [p for p in packages if p in {"linux-image-amd64", "linux-image-cloud-amd64"}]
    candidate = ""
    for p in meta:
        c, o, e = ssh.exec(f"LC_ALL=C apt-cache policy {shlex.quote(p)}", timeout=60)
        _require(c == 0, f"apt-cache policy failed for {p}: exit={c}")
        m = re.search(r"^\s*Candidate:\s*(\S+)", o or "", re.M)
        if not m:
            continue
        cand = m.group(1).strip()
        if version_at_least(cand, a.fixed_version):
            candidate = cand
            break
        candidate = candidate or cand
    _require(bool(candidate) and version_at_least(candidate, a.fixed_version),
             f"apt candidate {candidate or 'none'} is below fixed threshold {a.fixed_version} for {a.release_codename}")
    sim_cmd = f"DEBIAN_FRONTEND=noninteractive apt-get -s install -y --no-install-recommends {pkgs_q}"
    c, o, e = ssh.exec(sim_cmd, timeout=180)
    _require(c == 0, f"apt simulate failed: exit={c} {str(e or o or '')[:300]}")
    sim_out = o or ""
    sim_problem = []
    if "not going to be installed" in sim_out or re.search(r"(?m)^E:\s", sim_out):
        sim_problem.append("apt simulation reports packages that will not be installed")
    if sim_problem:
        raise _ActionFailure("install preflight failed: " + "; ".join(sim_problem), {
            "status": "PRECHECK_FAILED", "changed": False, "failures": sim_problem,
            "checks": pre["checks"], "simulation_tail": sim_out[-1200:],
            "message": "apt simulation failed; no package was installed",
        })
    install_cmd = f"DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold {pkgs_q}"
    code, out, err = ssh.exec(install_cmd, timeout=900)
    if code != 0:
        raise RuntimeError(f"kernel package install failed: exit={code} {str(err or out or '')[-500:]}")
    after = _read_assessment(ssh, server)
    _require(_installed_fixed(after), f"install finished but no installed linux-image >= {a.fixed_version} was found")
    initrd = _initramfs_check(ssh, after)
    if not initrd["ok"]:
        raise _ActionFailure("installed kernel has no matching initramfs in /boot", {
            "status": "INSTALL_POSTCHECK_FAILED", "changed": True, "requires_reboot": True,
            "installed_after": after.installed_kernel_packages, "initramfs": initrd,
            "warnings": pre["checks"].get("warnings") or [],
            "message": "do not reboot until initramfs is repaired; package is installed but boot is not verified",
        })
    return {"status": "PATCHED_INSTALLED", "changed": True, "requires_reboot": True,
            "target_fix_version": a.fixed_version, "candidate_version": candidate,
            "installed_after": after.installed_kernel_packages,
            "preflight_checks": pre["checks"], "initramfs": initrd,
            "running_kernel": after.running_kernel, "running_source_version": after.running_source_version,
            "message": "fixed kernel installed; reboot required before the host is considered fixed"}


def _wait_for_kernel(connect, server: str, expected_kernel: str, timeout_s: float, *, min_not_old: str = "", min_source_version: str = "") -> Assessment:
    """Reconnect after reboot until expected kernel is running. Raises on timeout."""
    deadline = _monotonic() + timeout_s
    last_error = ""
    while True:
        try:
            ssh, _srv = connect(server)
            try:
                a = _read_assessment(ssh, server)
            finally:
                try:
                    ssh.close()
                except Exception:
                    pass
            fixed_ok = not min_source_version or version_at_least(a.running_source_version, min_source_version)
            if a.running_kernel and ((expected_kernel and a.running_kernel == expected_kernel) or (not expected_kernel and min_not_old and a.running_kernel != min_not_old and fixed_ok)):
                return a
            last_error = f"running kernel is still {a.running_kernel}"
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        if _monotonic() >= deadline:
            raise TimeoutError(last_error or "host did not become reachable after reboot")
        _sleep(REBOOT_POLL_SECONDS)


def _reboot_cmd(ssh) -> None:
    try:
        ssh.exec("systemctl reboot || /sbin/reboot", timeout=15)
    except Exception:
        pass


# ── business health gate around reboots ─────────────────────────────────────
def _business_health_snapshot(ssh) -> dict[str, Any]:
    """Read-only snapshot of systemd units, docker containers and pm2 apps."""
    warnings: list[str] = []
    systemd = {"available": False, "running": [], "failed": []}
    docker = {"available": False, "unreadable": False, "running": []}
    pm2 = {"available": False, "unreadable": False, "online": []}
    code, out, _err = ssh.exec(
        "command -v systemctl >/dev/null 2>&1 || { echo @@NO_SYSTEMD; exit 0; }; "
        "echo @@SYSTEMD_RUNNING; systemctl list-units --type=service --state=running --no-legend --plain 2>/dev/null | awk '{print $1}'; "
        "echo @@SYSTEMD_FAILED; systemctl list-units --type=service --state=failed --no-legend --plain 2>/dev/null | awk '{print $1}'", timeout=30)
    text = out or ""
    if "@@SYSTEMD_RUNNING" in text:
        systemd["available"] = True
        section = ""
        for line in text.splitlines():
            if line.startswith("@@"):
                section = line.strip()
                continue
            name = line.split()[0] if line.split() else ""
            if not name:
                continue
            if section == "@@SYSTEMD_RUNNING":
                systemd["running"].append(name)
            elif section == "@@SYSTEMD_FAILED" and name not in systemd["failed"]:
                systemd["failed"].append(name)
    else:
        warnings.append("systemctl unavailable; systemd unit health cannot be checked")
    code, out, _err = ssh.exec(
        "command -v docker >/dev/null 2>&1 || { echo @@NO_DOCKER; exit 0; }; "
        "echo @@DOCKER; docker ps --format '{{.Names}}|{{.State}}' 2>/dev/null || echo @@DOCKER_ERROR", timeout=30)
    text = out or ""
    if "@@DOCKER_ERROR" in text:
        docker["unreadable"] = True
        warnings.append("docker CLI present but docker ps failed; container health cannot be checked")
    elif "@@DOCKER" in text:
        docker["available"] = True
        for line in text.split("@@DOCKER", 1)[1].splitlines():
            if line.startswith("@@"):
                break
            name, _sep, state = line.strip().partition("|")
            if name and state == "running" and name not in docker["running"]:
                docker["running"].append(name)
    code, out, _err = ssh.exec(
        "command -v pm2 >/dev/null 2>&1 || { echo @@NO_PM2; exit 0; }; "
        "echo @@PM2; pm2 jlist 2>/dev/null | tr -d '\\n' || echo @@PM2_ERROR", timeout=30)
    text = out or ""
    if "@@PM2_ERROR" in text:
        pm2["unreadable"] = True
        warnings.append("pm2 CLI present but pm2 jlist failed; pm2 health cannot be checked")
    elif "@@PM2" in text:
        pm2["available"] = True
        payload = text.split("@@PM2", 1)[1].strip()
        try:
            items = json.loads(payload) if payload else []
            if not isinstance(items, list):
                raise ValueError("pm2 jlist is not a list")
            for item in items:
                env = item.get("pm2_env") if isinstance(item, dict) else None
                name = (item.get("name") if isinstance(item, dict) else "") or ((env or {}).get("name") if isinstance(env, dict) else "")
                status = (env or {}).get("status") if isinstance(env, dict) else None
                if name and status == "online" and name not in pm2["online"]:
                    pm2["online"].append(name)
        except Exception as exc:
            pm2["unreadable"] = True
            warnings.append(f"pm2 jlist could not be parsed: {type(exc).__name__}")
    return {"systemd": systemd, "docker": docker, "pm2": pm2, "warnings": warnings}


def _health_inventory_available(snap: dict) -> bool:
    return any(bool(snap.get(k, {}).get("available")) for k in ("systemd", "docker", "pm2"))


def _health_precheck_failures(pre: dict, drain_confirmed_by: str) -> list[str]:
    problems: list[str] = []
    if not str(drain_confirmed_by or "").strip():
        problems.append("drain_confirmed_by is required before rebooting a host")
    if not _health_inventory_available(pre):
        problems.append("no service inventory (systemd/docker/pm2) could be read before reboot")
    failed = (pre.get("systemd") or {}).get("failed") or []
    if failed:
        problems.append("systemd has failed units before reboot: " + ", ".join(failed[:20]))
    return problems


def _health_compare(pre: dict, post: dict) -> dict[str, Any]:
    problems: list[str] = []
    for kind, running_key in (("systemd", "running"), ("docker", "running"), ("pm2", "online")):
        before = pre.get(kind) or {}
        after = post.get(kind) or {}
        if not before.get("available"):
            continue
        if not after.get("available"):
            problems.append(f"{kind} service inventory unavailable after reboot")
            continue
        missing = [name for name in (before.get(running_key) or []) if name not in (after.get(running_key) or [])]
        if missing:
            problems.append(f"{kind} services not back after reboot: " + ", ".join(missing[:20]))
        if kind == "systemd":
            failed = after.get("failed") or []
            if failed:
                problems.append("systemd units failed after reboot: " + ", ".join(failed[:20]))
    return {"verified": not problems, "pre": pre, "post": post, "problems": problems}


def _capture_health_on_fresh_connection(connect, server: str) -> dict[str, Any]:
    ssh, _srv = connect(server)
    try:
        return _business_health_snapshot(ssh)
    finally:
        try:
            ssh.close()
        except Exception:
            pass


# ── removing the tls mitigation once a fixed kernel actually runs ───────────
def _remove_mitigation(ssh, a: Assessment) -> dict[str, Any]:
    """Remove only the exact install-block line; keep unrelated modprobe config."""
    if not (a.running_source_version and a.fixed_version and version_at_least(a.running_source_version, a.fixed_version)):
        raise _ActionFailure("refusing to remove tls mitigation while the running kernel is not fixed", {
            "status": "MITIGATION_REMOVE_BLOCKED", "running_kernel": a.running_kernel,
            "running_source_version": a.running_source_version, "fixed_version": a.fixed_version,
            "mitigation_effective": a.mitigation_effective, "requires_action": True,
        })
    present = _mitigation_effective(ssh)
    if not present:
        return {"status": "MITIGATION_REMOVED", "changed": False, "mitigation_effective": False,
                "mitigation_path": MITIGATION_PATH, "running_kernel": a.running_kernel,
                "running_source_version": a.running_source_version, "requires_action": False}
    line_q = shlex.quote(MITIGATION_LINE)
    cmd = (f"set -e; f={MITIGATION_PATH}; if [ -e \"$f\" ]; then tmp=\"$(mktemp)\"; "
           f"grep -vxF {line_q} \"$f\" > \"$tmp\" || true; "
           f"if [ -s \"$tmp\" ]; then cat \"$tmp\" > \"$f\"; chmod 0644 \"$f\"; else rm -f \"$f\"; fi; rm -f \"$tmp\"; fi")
    code, out, err = ssh.exec(cmd, timeout=60)
    if code != 0:
        raise _ActionFailure(f"failed to remove tls mitigation line: exit={code} {str(err or out or '')[:300]}", {
            "status": "MITIGATION_REMOVE_FAILED", "mitigation_effective": _mitigation_effective(ssh)})
    still = _mitigation_effective(ssh)
    if still:
        raise _ActionFailure("tls mitigation line is still present after removal", {
            "status": "MITIGATION_REMOVE_FAILED", "mitigation_effective": True})
    return {"status": "MITIGATION_REMOVED", "changed": True, "mitigation_effective": False,
            "mitigation_path": MITIGATION_PATH, "running_kernel": a.running_kernel,
            "running_source_version": a.running_source_version, "fixed_version": a.fixed_version,
            "tls_loaded": a.tls_loaded, "requires_action": False}


def _execute_reboot(connect, ssh, server: str, a: Assessment, params: dict) -> tuple[dict, Assessment]:
    _require(bool(a.fixed_version), f"unsupported or unknown Debian release: {a.release_codename or '?'}")
    _require(_installed_fixed(a), f"no installed kernel package >= {a.fixed_version}; refusing to reboot")
    pre_health = _business_health_snapshot(ssh)
    health_problems = _health_precheck_failures(pre_health, str(params.get("drain_confirmed_by") or ""))
    if health_problems:
        raise _ActionFailure("reboot precheck failed: " + "; ".join(health_problems), {
            "status": "BUSINESS_HEALTH_PRECHECK_FAILED", "changed": False, "business_health": {"pre": pre_health, "problems": health_problems},
            "message": "host was not rebooted: fix failed units or restore health visibility first",
        })
    old_kernel = a.running_kernel
    _reboot_cmd(ssh)
    try:
        after = _wait_for_kernel(connect, server, "", float(params.get("reboot_timeout_seconds") or REBOOT_TIMEOUT_SECONDS), min_not_old=old_kernel, min_source_version=a.fixed_version)
    except TimeoutError as exc:
        err = {"status": "REBOOT_PENDING", "old_kernel": old_kernel, "message": f"reboot not verified: {exc}", "requires_reboot": True}
        raise _ActionFailure(str(exc), err)
    if not version_at_least(after.running_source_version, after.fixed_version):
        err = {"status": "PATCHED_INSTALLED", "old_kernel": old_kernel, "running_kernel": after.running_kernel,
               "running_source_version": after.running_source_version, "message": "host rebooted but did not enter a fixed kernel"}
        raise _ActionFailure("rebooted kernel is not fixed", err)
    post_health = _capture_health_on_fresh_connection(connect, server)
    health = _health_compare(pre_health, post_health)
    if not health["verified"]:
        raise _ActionFailure("host rebooted into a fixed kernel but business services are not healthy", {
            "status": "BUSINESS_HEALTH_FAILED", "changed": True, "old_kernel": old_kernel,
            "running_kernel": after.running_kernel, "running_source_version": after.running_source_version,
            "fixed_version": after.fixed_version, "tls_loaded": after.tls_loaded, "requires_reboot": False,
            "business_health": health, "requires_action": True,
            "message": "do not proceed to the next host; inspect failed/missing services before any rollback decision",
        })
    return {"status": "VERIFIED", "changed": True, "old_kernel": old_kernel, "running_kernel": after.running_kernel,
            "running_source_version": after.running_source_version, "fixed_version": after.fixed_version,
            "tls_loaded": after.tls_loaded, "requires_reboot": False, "business_health": health}, after


class _ActionFailure(RuntimeError):
    def __init__(self, message: str, detail: dict):
        super().__init__(message)
        self.detail = detail


def _run_target(db, action_type: str, params: dict, server: str, connect, operator: str) -> tuple[dict, Assessment | None]:
    ssh, _srv = connect(server)
    try:
        a = _read_assessment(ssh, server)
        if action_type == "TLS_MITIGATE":
            _upsert_baseline(db, server, a, ssh)
            res = _apply_mitigation(ssh, bool(params.get("unload_if_unused", True)))
            res.update({"running_kernel": a.running_kernel, "running_source_version": a.running_source_version})
            return res, None
        if action_type == "KERNEL_INSTALL":
            _upsert_baseline(db, server, a, ssh)
            res = _execute_install(ssh, server, a, params, db, operator)
            res["running_kernel"] = a.running_kernel
            res["fixed_version"] = a.fixed_version
            return res, None
        if action_type == "KERNEL_VERIFY":
            ok = bool(a.running_source_version and a.fixed_version and version_at_least(a.running_source_version, a.fixed_version))
            if not ok:
                detail = {"status": a.status, "running_kernel": a.running_kernel, "running_source_version": a.running_source_version,
                          "fixed_version": a.fixed_version, "tls_loaded": a.tls_loaded, "requires_reboot": a.status == "PATCHED_INSTALLED",
                          "message": f"kernel not verified: {a.status}"}
                raise _ActionFailure(detail["message"], detail)
            if params.get("require_mitigation") and not _mitigation_effective(ssh):
                raise _ActionFailure("tls mitigation rule missing", {"status": a.status, "mitigation_effective": False})
            return {"status": "VERIFIED", "running_kernel": a.running_kernel, "running_source_version": a.running_source_version,
                    "running_package": a.running_package, "fixed_version": a.fixed_version, "tls_loaded": a.tls_loaded,
                    "tls_refcount": a.tls_refcount, "mitigation_present": a.mitigation_present,
                    "mitigation_effective": a.mitigation_effective, "installed_kernel_packages": a.installed_kernel_packages,
                    "requires_action": False}, a
        if action_type == "HOST_REBOOT":
            _upsert_baseline(db, server, a, ssh)
            res, after = _execute_reboot(connect, ssh, server, a, params)
            return res, after
        if action_type == "MITIGATION_REMOVE":
            res = _remove_mitigation(ssh, a)
            res["changed"] = bool(res.get("changed"))
            return res, a
        if action_type == "KERNEL_ROLLBACK":
            from app.db.models import KernelBaseline
            baseline = (db.query(KernelBaseline).filter(KernelBaseline.server_name == server, KernelBaseline.cve_id == CVE_ID).first() if db is not None else None)
            if baseline is None:
                raise _ActionFailure("no recorded pre-change baseline for rollback", {"status": "ROLLBACK_BLOCKED", "message": "missing kernel baseline"})
            if params.get("old_kernel") and params["old_kernel"] != baseline.old_kernel:
                raise _ActionFailure("old_kernel does not match recorded baseline", {"status": "ROLLBACK_BLOCKED"})
            target = baseline.old_kernel
            if a.running_kernel == target:
                m = _apply_mitigation(ssh)
                res = {**m, "running_kernel": a.running_kernel, "requires_action": True,
                       "message": "already running baseline kernel; mitigation restored"}
                # A rollback is never reported as MITIGATED: the running kernel is
                # still vulnerable, only the tls mitigation rule was restored.
                res["status"] = "ROLLED_BACK_UNPATCHED"
                return res, a
            entries = parse_grub_entries(_grub_cfg(ssh))
            chosen = next((e for e in entries if e.get("index") == baseline.old_boot_index and e.get("title") == baseline.old_boot_entry and e.get("kernel") == target), None) if baseline.old_boot_index else None
            if chosen is None:
                raise _ActionFailure("recorded baseline boot entry not found in current grub.cfg; refusing to guess", {"status": "ROLLBACK_BLOCKED", "old_kernel": target, "old_boot_index": baseline.old_boot_index})
            pre_health = _business_health_snapshot(ssh)
            health_problems = _health_precheck_failures(pre_health, str(params.get("drain_confirmed_by") or ""))
            if health_problems:
                raise _ActionFailure("rollback precheck failed: " + "; ".join(health_problems), {
                    "status": "BUSINESS_HEALTH_PRECHECK_FAILED", "changed": False, "old_kernel": target,
                    "business_health": {"pre": pre_health, "problems": health_problems},
                    "message": "host was not rebooted for rollback: fix failed units or restore health visibility first",
                })
            code, out, err = ssh.exec(f"grub-reboot {shlex.quote(chosen['index'])}", timeout=30)
            if code != 0:
                raise _ActionFailure(f"grub-reboot failed: exit={code} {str(err or out or '')[:200]}", {"status": "ROLLBACK_BLOCKED"})
            c2, o2, e2 = ssh.exec("grub-editenv list", timeout=30)
            if c2 != 0 or f"next_entry={chosen['index']}" not in (o2 or ""):
                raise _ActionFailure("grub-reboot did not record the expected one-time boot entry", {"status": "ROLLBACK_BLOCKED", "grub_env": str(o2 or "")[:200]})
            _reboot_cmd(ssh)
            try:
                after = _wait_for_kernel(connect, server, target, float(params.get("reboot_timeout_seconds") or REBOOT_TIMEOUT_SECONDS))
            except TimeoutError as exc:
                raise _ActionFailure(str(exc), {"status": "ROLLBACK_PENDING", "old_kernel": target, "message": f"rollback reboot not verified: {exc}"})
            # The pre-reboot SSH connection is usually dead after the host comes
            # back; restore the tls mitigation on a fresh connection.
            fresh, _srv = connect(server)
            try:
                m = _apply_mitigation(fresh)
                if not _mitigation_effective(fresh):
                    raise _ActionFailure("rolled back to old kernel but mitigation could not be verified", {"status": "ROLLBACK_PENDING", "old_kernel": target})
            finally:
                try:
                    fresh.close()
                except Exception:
                    pass
            post_health = _capture_health_on_fresh_connection(connect, server)
            health = _health_compare(pre_health, post_health)
            if not health["verified"]:
                raise _ActionFailure("rolled back to baseline kernel but business services are not healthy", {
                    "status": "BUSINESS_HEALTH_FAILED", "changed": True, "old_kernel": target,
                    "running_kernel": after.running_kernel, "running_source_version": after.running_source_version,
                    "mitigation_effective": True, "business_health": health, "requires_action": True,
                    "message": "do not proceed to the next host; inspect failed/missing services",
                })
            res = {**m, "changed": True, "running_kernel": after.running_kernel,
                   "running_source_version": after.running_source_version, "old_kernel": target, "requires_action": True,
                   "business_health": health,
                   "message": "rolled back to baseline kernel; host remains vulnerable and mitigation is restored"}
            res["status"] = "ROLLED_BACK_UNPATCHED"
            return res, after
        raise ValueError(f"unsupported kernel action: {action_type}")
    finally:
        try:
            ssh.close()
        except Exception:
            pass


def execute_kernel_action(db, action_type: str, action_parameters: dict, targets: list[str], *, operator: str = "", approval_id: str | None = None, plan_id: str | None = None, step_key: str | None = None, connect=None) -> dict[str, Any]:
    """Run one frozen kernel action over targets; raise on any target failure."""
    from app.services.approval_executor import MultiTargetExecutionError
    action_type = str(action_type or "").strip().upper()
    params = normalize_kernel_parameters(action_type, action_parameters, targets)
    if action_type == "KERNEL_EXCEPTION":
        raise ValueError("KERNEL_EXCEPTION is handled by record_kernel_exception")
    if connect is None:
        from app.services.tool_adapters.server_tools import _connect as connect
    results: list[dict[str, Any]] = []
    for server in targets:
        entry: dict[str, Any] = {"server": server, "ok": False}
        holder: str | None = None
        try:
            violation = _window_violation(params)
            if violation is not None:
                raise _ActionFailure(str(violation.get("message") or "maintenance window is not open"), violation)
            if action_type in KERNEL_HOST_LOCK_ACTIONS:
                holder = _acquire_host_lock(db, server, action_type, params, approval_id=approval_id, plan_id=plan_id)
            result, after = _run_target(db, action_type, params, server, connect, operator)
            entry.update({"ok": True, **result})
            _record_event(db, server, action_type, str(result.get("status") or "OK"), approval_id=approval_id, plan_id=plan_id, step_key=step_key, operator=operator, detail={k: v for k, v in result.items() if k not in {"results"}})
            if after is not None:
                entry["state"] = {"running_kernel": after.running_kernel, "running_source_version": after.running_source_version,
                                  "tls_loaded": after.tls_loaded, "mitigation_effective": after.mitigation_effective}
        except _ActionFailure as exc:
            entry.update({"error": str(exc), "detail": exc.detail})
            _record_event(db, server, action_type, str(exc.detail.get("status") or "FAILED"), approval_id=approval_id, plan_id=plan_id, step_key=step_key, operator=operator, detail=exc.detail)
        except Exception as exc:
            entry.update({"error": f"{type(exc).__name__}: {exc}"})
            _record_event(db, server, action_type, "FAILED", approval_id=approval_id, plan_id=plan_id, step_key=step_key, operator=operator, detail={"error": entry["error"]})
        finally:
            try:
                _release_host_lock(db, server, holder)
            except Exception:
                pass
        results.append(entry)
    success_count = sum(1 for r in results if r.get("ok"))
    detail = {"action": action_type, "action_parameters": {k: v for k, v in params.items() if k != "targets"}, "targets": targets,
              "results": results, "success_count": success_count, "fail_count": len(results) - success_count}
    if success_count != len(results):
        detail["message"] = f"{action_type} 未全部成功: {success_count}/{len(results)}；失败目标: " + ", ".join(
            f"{r['server']}({r.get('error') or (r.get('detail') or {}).get('status') or 'failed'})" for r in results if not r.get("ok"))
        raise MultiTargetExecutionError(detail)
    if action_type == "HOST_REBOOT" or action_type == "KERNEL_ROLLBACK":
        first = results[0]
        detail["status"] = first.get("status")
        detail["message"] = f"{action_type}: {first.get('status')} on {targets[0]}"
    elif action_type == "KERNEL_VERIFY":
        detail["status"] = "VERIFIED"
        detail["message"] = f"KERNEL_VERIFY: {success_count}/{len(results)} 通过"
    elif action_type == "MITIGATION_REMOVE":
        detail["status"] = "MITIGATION_REMOVED"
        detail["message"] = f"MITIGATION_REMOVE: {success_count}/{len(results)} tls 缓解已移除（运行内核已修复）"
    else:
        detail["message"] = f"{action_type}: {success_count}/{len(results)} 成功"
        if any(r.get("requires_reboot") for r in results):
            detail["requires_reboot"] = True
    return detail


def record_kernel_exception(db, actor: str, action_parameters: dict) -> dict[str, Any]:
    from app.db.models import KernelException
    params = normalize_kernel_parameters("KERNEL_EXCEPTION", action_parameters, action_parameters.get("targets") or [])
    server = params["targets"][0]
    existing = db.query(KernelException).filter(KernelException.server_name == server, KernelException.cve_id == CVE_ID, KernelException.status == "ACTIVE").first()
    if existing is not None:
        raise ValueError(f"an active exception already exists for {server}")
    row = KernelException(server_name=server, cve_id=CVE_ID, owner=params["owner"], approved_by=actor,
                          due_at=_parse_iso(params["due_at"]), compensating_control=params["compensating_control"],
                          reason=params["reason"], status="ACTIVE", created_at=_utcnow(), updated_at=_utcnow())
    db.add(row)
    db.commit()
    db.refresh(row)
    _record_event(db, server, "KERNEL_EXCEPTION", "EXCEPTION_ACCEPTED", operator=actor, detail={"exception_id": row.id, "due_at": params["due_at"], "owner": params["owner"]})
    return {"status": "EXCEPTION_ACCEPTED", "exception_id": row.id, "server": server, "due_at": params["due_at"], "owner": params["owner"]}
