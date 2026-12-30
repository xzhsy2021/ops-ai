"""资源监控平台（ServerStatus-Rust，ssr.attahub.com）只读接入服务。

平台只提供"最新一次采样"的快照（GET /json/stats.json，Basic Auth），没有历史序列接口，
也没有告警/巡检/操作接口。字段单位按 ServerStatus-Rust 上游实现：
- memory_* / swap_*：MiB（psutil.virtual_memory() / swap_memory()）
- hdd_*：GiB，所有本地可统计挂载点的合计（无 inode、无逐挂载点明细）
- cpu：psutil.cpu_percent(interval) 单次采样百分比
- network_rx / network_tx：当前速率（bytes/s）；network_in / network_out：累计字节

与 OPS 巡检的关系（重要，避免误当作等价替代）：
- OPS MEMORY 默认优先用 /proc/meminfo 的 MemAvailable 计算使用率；平台是 psutil 的 used/total。
- OPS DISK 逐挂载点检查空间与 inode（含系统分区偏移、NFS stale 规则）；平台只有汇总值。
- OPS PROCESS_PORT 需要连续 CPU 采样、进程/端口明细；平台只有单次 cpu 百分比与计数。
所以本模块只给出"补充信号"（evaluation），不写 InspectionRun/InspectionIssue，
也不修改任何巡检调度或阈值配置。
"""
from __future__ import annotations

import logging
import math
import os
import time
from typing import Any, Dict, List, Optional

import httpx

from app.db.models import Server

logger = logging.getLogger(__name__)

# 平台快照路径（ServerStatus-Rust 前端唯一数据接口）
STATS_PATH = "/json/stats.json"

# 默认阈值从 OPS InspectionItemConfig 继承（见 thresholds_for），这里只给缺省兜底。
_DEFAULT_MEMORY = {"mem_high_pct": 95.0, "mem_medium_pct": 85.0, "swap_high_pct": 50.0, "swap_critical_pct": 80.0}
_DEFAULT_DISK = {"high_pct": 90.0, "medium_pct": 75.0}

COVERAGE: Dict[str, Any] = {
    "platform_signals": ["cpu", "load", "memory", "swap", "disk (all local mounts summary)", "network rate", "uptime"],
    "equivalent_replacements": [],
    "evaluated_here": ["memory", "swap", "disk (summary)"],
    "informational_only": ["cpu", "load", "network rate", "uptime"],
    "differences": [
        "MEMORY: platform = psutil virtual_memory used/total; OPS defaults to /proc/meminfo MemAvailable, so percentages differ",
        "DISK: platform = aggregate of valid local mount points, no inode / per-mount detail; OPS checks each mount and inode, with system mount offset and NFS stale rules; cannot replace DISK inspection",
        "CPU: platform = single psutil.cpu_percent sample; OPS PROCESS_PORT requires cpu_sample_count consecutive samples plus process/port detail",
        "No SERVICE_STATUS / BACKUP / security inspection data; platform has no history or alert API, only the latest snapshot",
    ],
    "writes_inspection_issues": False,
    "changes_inspection_schedules": False,
}


class MonitoringPlatformError(RuntimeError):
    """平台未配置、不可达或返回了无法解析的数据。"""


class MonitoringServerNotFound(LookupError):
    pass


class MonitoringAliasNotFound(ValueError):
    pass


class MonitoringAliasConflict(RuntimeError):
    pass


def get_config() -> Dict[str, Any]:
    """每次调用时读取环境变量，便于测试/热更新；不要把凭据写进仓库。"""
    url = (os.getenv("MONITORING_PLATFORM_URL") or "").strip().rstrip("/")
    username = (os.getenv("MONITORING_PLATFORM_USERNAME") or "").strip()
    password = os.getenv("MONITORING_PLATFORM_PASSWORD") or ""
    try:
        timeout = float(os.getenv("MONITORING_PLATFORM_TIMEOUT_SECONDS", "10") or "10")
    except ValueError:
        timeout = 10.0
    try:
        stale = int(os.getenv("MONITORING_PLATFORM_STALE_SECONDS", "300") or "300")
    except ValueError:
        stale = 300
    return {
        "url": url,
        "username": username,
        "password": password,
        "configured": bool(url and username and password),
        "timeout_seconds": max(1.0, timeout),
        "stale_seconds": max(30, stale),
    }


def _num(value: Any) -> Optional[float]:
    try:
        if value is None or isinstance(value, bool):
            return None
        num = float(value)
        return num if math.isfinite(num) else None
    except (TypeError, ValueError):
        return None


def _pct(used: Optional[float], total: Optional[float]) -> Optional[float]:
    if used is None or total is None or total <= 0:
        return None
    return round(max(0.0, used) / total * 100.0, 2)


def normalize_server(item: Dict[str, Any]) -> Dict[str, Any]:
    """把平台原始 server 对象归一成稳定、带单位的字段（保留原始字段名做后缀）。"""
    mem_used = _num(item.get("memory_used"))
    mem_total = _num(item.get("memory_total"))
    swap_used = _num(item.get("swap_used"))
    swap_total = _num(item.get("swap_total"))
    hdd_used = _num(item.get("hdd_used"))
    hdd_total = _num(item.get("hdd_total"))
    return {
        "alias": item.get("alias"),
        "type": item.get("type"),
        "location": item.get("location"),
        "online": bool(item.get("online4")) or bool(item.get("online6")),
        "online4": bool(item.get("online4")),
        "online6": bool(item.get("online6")),
        "uptime": item.get("uptime"),
        "cpu_pct": _num(item.get("cpu")),
        "load_1": _num(item.get("load_1")),
        "load_5": _num(item.get("load_5")),
        "load_15": _num(item.get("load_15")),
        "memory_used_mib": mem_used,
        "memory_total_mib": mem_total,
        "memory_pct": _pct(mem_used, mem_total),
        "swap_used_mib": swap_used,
        "swap_total_mib": swap_total,
        "swap_pct": _pct(swap_used, swap_total),
        "disk_used_gib": hdd_used,
        "disk_total_gib": hdd_total,
        "disk_pct": _pct(hdd_used, hdd_total),
        "network_rx_bytes_per_s": _num(item.get("network_rx")),
        "network_tx_bytes_per_s": _num(item.get("network_tx")),
        "network_in_bytes": _num(item.get("network_in")),
        "network_out_bytes": _num(item.get("network_out")),
        "latest_ts": _num(item.get("latest_ts")),
        "labels": item.get("labels"),
    }


def fetch_snapshot(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """拉取并归一平台快照。失败抛 MonitoringPlatformError（错误信息不含凭据）。"""
    cfg = config or get_config()
    if not cfg.get("configured"):
        raise MonitoringPlatformError(
            "资源监控平台未配置：需要 MONITORING_PLATFORM_URL / MONITORING_PLATFORM_USERNAME / MONITORING_PLATFORM_PASSWORD"
        )
    url = cfg["url"] + STATS_PATH
    try:
        resp = httpx.get(
            url,
            auth=httpx.BasicAuth(cfg["username"], cfg["password"]),
            timeout=cfg["timeout_seconds"],
            follow_redirects=True,
        )
    except httpx.HTTPError as exc:
        raise MonitoringPlatformError(f"连接资源监控平台失败：{type(exc).__name__}: {exc}") from exc
    if resp.status_code != 200:
        raise MonitoringPlatformError(f"资源监控平台返回 HTTP {resp.status_code}")
    try:
        payload = resp.json()
    except ValueError as exc:
        raise MonitoringPlatformError("资源监控平台返回的不是合法 JSON") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("servers"), list):
        raise MonitoringPlatformError("资源监控平台响应缺少 servers 列表")
    servers: List[Dict[str, Any]] = []
    for raw in payload["servers"]:
        if isinstance(raw, dict) and raw.get("alias"):
            servers.append(normalize_server(raw))
    updated = _num(payload.get("updated"))
    return {
        "updated": int(updated) if updated is not None else None,
        "servers": servers,
        "by_alias": {s["alias"]: s for s in servers},
    }


def _get_alias(row: Any) -> Optional[str]:
    meta = getattr(row, "metadata_json", None)
    if not isinstance(meta, dict):
        return None
    alias = meta.get("monitor_alias")
    if isinstance(alias, str) and alias.strip():
        return alias.strip()
    return None


def _threshold_number(src: Dict[str, Any], key: str, default: float) -> float:
    try:
        value = src.get(key, default)
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def thresholds_for(db=None) -> Dict[str, Dict[str, float]]:
    """从 OPS 现有 MEMORY / DISK 阈值配置读取，保持与巡检中心单一数据源一致。"""
    try:
        from app.services.inspection_center import _load_thresholds

        all_thresholds = _load_thresholds(db) or {}
    except Exception:
        logger.warning("读取 OPS 巡检阈值失败，监控评估使用内置默认阈值", exc_info=True)
        all_thresholds = {}
    mem_src = all_thresholds.get("MEMORY") or {}
    disk_src = all_thresholds.get("DISK") or {}
    return {
        "MEMORY": {k: _threshold_number(mem_src, k, v) for k, v in _DEFAULT_MEMORY.items()},
        "DISK": {k: _threshold_number(disk_src, k, v) for k, v in _DEFAULT_DISK.items()},
    }


def _grade_signal(code: str, label: str, value: Optional[float], high: float, medium: float) -> Optional[Dict[str, Any]]:
    if value is None:
        return None
    if value >= high:
        level, threshold = "high", high
    elif value >= medium:
        level, threshold = "medium", medium
    else:
        level, threshold = "ok", None
    message = f"{label} {value}%"
    if threshold is not None:
        message += f" (threshold {threshold}%)"
    return {"code": code, "level": level, "value_pct": value, "threshold_pct": threshold, "message": message}


_LEVEL_RANK = {"ok": 0, "unknown": 0, "medium": 1, "high": 2, "offline": 2}


def evaluate_server(server: Dict[str, Any], thresholds: Dict[str, Dict[str, float]]) -> Dict[str, Any]:
    """按 OPS 阈值给单台平台快照评级。仅内存/Swap/磁盘汇总；CPU 等只展示不计级。"""
    if not server.get("online"):
        return {
            "level": "offline",
            "signals": [{"code": "online", "level": "offline", "message": "平台 online4 / online6 均为 false"}],
        }
    mem = thresholds.get("MEMORY") or _DEFAULT_MEMORY
    disk = thresholds.get("DISK") or _DEFAULT_DISK
    signals = [
        _grade_signal("memory", "memory", server.get("memory_pct"), _threshold_number(mem, "mem_high_pct", 95.0), _threshold_number(mem, "mem_medium_pct", 85.0)),
        _grade_signal("swap", "swap", server.get("swap_pct"), _threshold_number(mem, "swap_critical_pct", 80.0), _threshold_number(mem, "swap_high_pct", 50.0)),
        _grade_signal("disk", "disk (all mounts summary)", server.get("disk_pct"), _threshold_number(disk, "high_pct", 90.0), _threshold_number(disk, "medium_pct", 75.0)),
    ]
    signals = [s for s in signals if s is not None]
    if not signals:
        return {"level": "unknown", "signals": [], "note": "platform snapshot has no usable memory/swap/disk values"}
    level = max((s["level"] for s in signals), key=lambda lv: _LEVEL_RANK.get(lv, 0))
    return {"level": level, "signals": signals}


def _row_report(row: Server, snapshot: Dict[str, Any], thresholds: Dict[str, Dict[str, float]]) -> Dict[str, Any]:
    alias = _get_alias(row)
    platform = snapshot["by_alias"].get(alias) if alias else None
    item: Dict[str, Any] = {
        "name": row.name,
        "host": row.host,
        "status": row.status,
        "monitor_alias": alias,
        "mapped": bool(alias),
        "platform": platform,
        "evaluation": evaluate_server(platform, thresholds) if platform else None,
    }
    if alias and platform is None:
        item["warning"] = f"monitor_alias '{alias}' 在平台当前快照中不存在（别名是否改名或主机已移除？）"
    return item


def _rows(db) -> List[Server]:
    return db.query(Server).order_by(Server.name.asc()).all()


def _platform_meta(snapshot: Dict[str, Any], cfg: Dict[str, Any], now: Optional[float] = None) -> Dict[str, Any]:
    now = time.time() if now is None else now
    updated = snapshot.get("updated")
    age = round(now - updated, 1) if updated is not None else None
    servers = snapshot["servers"]
    return {
        "updated": updated,
        "age_seconds": age,
        "stale": age is None or age > cfg.get("stale_seconds", 300),
        "stale_after_seconds": cfg.get("stale_seconds", 300),
        "server_count": len(servers),
        "online_count": sum(1 for s in servers if s.get("online")),
    }


def overview(db) -> Dict[str, Any]:
    """概览：平台是否配置/新鲜度 + OPS 服务器映射覆盖率 + 信号等级汇总。"""
    cfg = get_config()
    rows = _rows(db)
    thresholds = thresholds_for(db)
    ops = {
        "server_count": len(rows),
        "mapped_count": sum(1 for r in rows if _get_alias(r)),
    }
    ops["unmapped_count"] = ops["server_count"] - ops["mapped_count"]
    base: Dict[str, Any] = {
        "configured": cfg["configured"],
        "platform": None,
        "error": None,
        "thresholds": thresholds,
        "coverage": COVERAGE,
        "ops": ops,
    }
    if not cfg["configured"]:
        base["error"] = "资源监控平台未配置：请设置 MONITORING_PLATFORM_URL / MONITORING_PLATFORM_USERNAME / MONITORING_PLATFORM_PASSWORD"
        return base
    try:
        snapshot = fetch_snapshot(cfg)
    except MonitoringPlatformError as exc:
        base["error"] = str(exc)
        return base
    reports = [_row_report(r, snapshot, thresholds) for r in rows]
    platform_meta = _platform_meta(snapshot, cfg)
    base["platform"] = platform_meta
    base["ops"].update({
        "resolved_count": sum(1 for item in reports if item["platform"] is not None),
        "missing_alias_count": sum(1 for item in reports if item.get("warning")),
    })
    summary: Dict[str, int] = {"high": 0, "medium": 0, "ok": 0, "offline": 0, "unknown": 0}
    for item in reports:
        level = (item.get("evaluation") or {}).get("level")
        if level in summary:
            summary[level] += 1
    if platform_meta["stale"]:
        base["warning"] = "平台快照 updated 已过期或缺失，评级仅供参考"
    base["evaluation_summary"] = summary
    return base


def servers_report(db) -> Dict[str, Any]:
    """逐台 OPS 服务器列出：显式映射的别名、平台归一指标、评估等级。仅显式映射，绝不启发式匹配。"""
    cfg = get_config()
    snapshot = fetch_snapshot(cfg)
    thresholds = thresholds_for(db)
    rows = _rows(db)
    reports = [_row_report(r, snapshot, thresholds) for r in rows]
    return {
        "platform": _platform_meta(snapshot, cfg),
        "thresholds": thresholds,
        "servers": reports,
    }


def set_server_mapping(db, server_name: str, alias: Optional[str], username: Optional[str] = None) -> Dict[str, Any]:
    """设置/清除一台 OPS 服务器到平台 alias 的显式映射（写入 Server.metadata_json.monitor_alias）。"""
    row = db.query(Server).filter(Server.name == server_name).first()
    if row is None:
        raise MonitoringServerNotFound(f"Server '{server_name}' not found")
    normalized: Optional[str]
    if alias is None:
        normalized = None
    elif isinstance(alias, str):
        normalized = alias.strip() or None
    else:
        raise MonitoringAliasNotFound("alias must be a string or null")
    if normalized is not None:
        snapshot = fetch_snapshot()
        if normalized not in snapshot["by_alias"]:
            raise MonitoringAliasNotFound(f"Alias '{normalized}' not found in monitoring platform snapshot")
        for other in _rows(db):
            if other.name == server_name:
                continue
            if _get_alias(other) == normalized:
                raise MonitoringAliasConflict(f"Alias '{normalized}' is already mapped to server '{other.name}'")
    meta = dict(row.metadata_json) if isinstance(row.metadata_json, dict) else {}
    previous = meta.get("monitor_alias")
    if normalized is None:
        meta.pop("monitor_alias", None)
    else:
        meta["monitor_alias"] = normalized
    row.metadata_json = meta
    db.commit()
    logger.info(
        "monitoring alias mapping updated: server=%s alias=%s previous=%s by=%s",
        server_name, normalized, previous, username or "-",
    )
    return {
        "name": row.name,
        "host": row.host,
        "monitor_alias": normalized,
        "previous_monitor_alias": previous if isinstance(previous, str) else None,
    }
