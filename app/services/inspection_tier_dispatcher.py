"""Inspection tier dispatcher (DB-driven, 3-tier DAILY/WEEKLY/MONTHLY).

设计要点：
- 目标统一为全量在线服务器（按 Server.status != "deleted" + ACTIVE 状态过滤），
  不再使用 target_filter 字段。
- 真正区分三级的是 `categories`（巡检项组合）。
- 月巡检 (MONTHLY) 默认 `require_approval=True`，首跑前需手动审批解锁。
- 配置文件不再依赖 yaml；DB 中的 3 行 tier 走 seed 脚本初始化。

使用方式（worker）：
    python -m app.services.inspection_tier_dispatcher --loop --interval 30
单次扫描：
    python -m app.services.inspection_tier_dispatcher --once
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import timezone as _dt_timezone
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    from croniter import croniter  # type: ignore
except ImportError:  # fallback: simple stub
    croniter = None

from sqlalchemy import select

from app.db import SessionLocal
from app.db.models import (
    InspectionTierSchedule,
    OperationJob,
    Server,
    _utcnow,
)

log = logging.getLogger("inspection.dispatcher")


def internal_dispatcher_enabled() -> bool:
    """OPS 应用启动时是否启用内部 tier 调度线程（默认关闭）。"""
    import os

    return str(os.getenv("OPS_TIER_DISPATCHER", "0")).strip().lower() in ("1", "true", "yes", "on")


# ──────────────────────────────────────────────────────────────────────────
# 工具函数
# ──────────────────────────────────────────────────────────────────────────

def compute_next_run_at(
    cron_expr: str,
    base: Optional[datetime] = None,
    tz_name: Optional[str] = None,
) -> Optional[datetime]:
    """从 cron 表达式计算下一次执行时间（naive UTC）。

    ``cron_expr`` 按 ``tz_name``（schedule.timezone，默认 Asia/Shanghai）的本地时间解释，
    返回值仍是 naive UTC，与库里 next_run_at / last_run_at 的存储口径一致。

    2026-12-17：croniter 缺失时曾静默降级成“每小时整点”，把每天一次的 daily-vitals
    放大成 24 次全量 SSH 巡检。现在缺依赖、cron 非法或时区非法一律返回 None，
    由调用方跳过该 schedule（绝不再兜底高频执行）。
    """
    if not croniter:
        log.error("croniter 未安装，无法解析 cron %r；该 schedule 本轮跳过（不会降级为每小时执行）", cron_expr)
        return None
    base = base or _utcnow()
    if base.tzinfo is None:
        base = base.replace(tzinfo=_dt_timezone.utc)
    else:
        base = base.astimezone(_dt_timezone.utc)
    try:
        tz = ZoneInfo(tz_name or "Asia/Shanghai")
    except (ZoneInfoNotFoundError, ValueError) as exc:
        log.warning("invalid schedule timezone %r: %s", tz_name, exc)
        return None
    try:
        itr = croniter(cron_expr, base.astimezone(tz))
        nxt = itr.get_next(datetime)
    except Exception as exc:  # noqa
        log.warning("croniter failed for %r: %s", cron_expr, exc)
        return None
    if nxt.tzinfo is None:
        nxt = nxt.replace(tzinfo=tz)
    return nxt.astimezone(_dt_timezone.utc).replace(tzinfo=None)


def resolve_target_servers_all() -> List[Server]:
    """拉取全量"可巡检"服务器（status != deleted 且 != disabled/offline）。

    注：与 inspection_center.ACTIVE_SERVER_STATUSES 保持一致语义。
    """
    db = SessionLocal()
    try:
        rows = db.execute(
            select(Server).where(
                Server.status.notin_(["deleted", "disabled", "offline", "inactive", "decommissioned"])
            )
        ).scalars().all()
        return list(rows)
    finally:
        db.close()


def build_category_args(categories: Any) -> List[str]:
    """把 tier.categories 翻译成 inspection.run 的 categories 参数（code 列表）。"""
    if not categories:
        return []
    if isinstance(categories, str):
        try:
            categories = json.loads(categories)
        except Exception:
            return []
    if not isinstance(categories, list):
        return []
    out: List[str] = []
    for item in categories:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict) and item.get("code"):
            out.append(str(item["code"]))
    # 去重保序
    seen = set()
    deduped: List[str] = []
    for c in out:
        if c not in seen:
            seen.add(c)
            deduped.append(c)
    return deduped


def evaluate_thresholds(issues: List[Any], thresholds: Dict[str, Any]) -> Tuple[str, List[str]]:
    """根据 issue 列表 + 阈值返回 (severity, reasons)。"""
    high = sum(1 for i in issues if (getattr(i, "risk_level", "") or "").lower() in ("high", "critical"))
    medium = sum(1 for i in issues if (getattr(i, "risk_level", "") or "").lower() == "medium")
    fail_below = int(thresholds.get("score_fail_below") or 70)
    high_limit = int(thresholds.get("high_issue_count") if thresholds.get("high_issue_count") is not None else 1)
    medium_limit = int(thresholds.get("medium_issue_count") or 3)
    reasons: List[str] = []
    if high >= high_limit:
        reasons.append(f"high_issues={high}>={high_limit}")
    if medium >= medium_limit:
        reasons.append(f"medium_issues={medium}>={medium_limit}")
    if reasons:
        return ("high" if high else "medium"), reasons
    return ("pass", [])


# ──────────────────────────────────────────────────────────────────────────
# 单个 tier 执行
# ──────────────────────────────────────────────────────────────────────────

def execute_tier(
    schedule: InspectionTierSchedule,
    *,
    job_id: str = "",
    created_by: str = "",
    include_security_daily: Optional[bool] = None,
    report_date: Optional[str] = None,
) -> Dict[str, Any]:
    """执行一个 tier，返回执行结果 dict。

    默认行为供内部调度器使用（自行创建一个 inspection_tier 任务）。
    外部应用通过统一任务中心触发时传入已入队的 job_id：复用该任务写进度、
    不重复创建任务，成功/失败由 job_service 收口；同时可强制合并每日安全日报
    并指定报告日期。
    """
    log.info(
        "▶ tier=%s name=%s cron=%s starting",
        schedule.tier, schedule.name, schedule.cron_expression,
    )

    # 解析 JSON 字段（ORM 读取后是 dict/list；如果 seed 直接写了 str 也能兼容）
    def _as_dict(v: Any) -> Dict[str, Any]:
        if isinstance(v, dict):
            return v
        if isinstance(v, str):
            try:
                return json.loads(v) if v.strip() else {}
            except Exception:
                return {}
        return {}

    def _as_list(v: Any) -> List[Any]:
        if isinstance(v, list):
            return v
        if isinstance(v, str):
            try:
                return json.loads(v) if v.strip() else []
            except Exception:
                return []
        return []

    thresholds = _as_dict(schedule.thresholds)
    categories = _as_list(schedule.categories)

    servers = resolve_target_servers_all()
    if not servers:
        msg = "no active servers"
        log.warning("  skip: %s", msg)
        return {"status": "skipped", "reason": msg, "server_count": 0}

    cat_codes = build_category_args(categories)
    log.info("  servers=%d categories=%s", len(servers), cat_codes)

    started = _utcnow()
    # 外部调用复用统一任务中心已创建的任务；内部调度才自行创建 inspection_tier 任务。
    external_job_id = str(job_id or "").strip()
    own_job_id = ""
    if not external_job_id:
        try:
            from uuid import uuid4

            job_db = SessionLocal()
            try:
                job = OperationJob(
                    id=uuid4().hex,
                    job_type="inspection_tier",
                    source="scheduler",
                    source_tool=f"tier:{schedule.tier}",
                    title=f"安全巡检 {schedule.tier}（{schedule.name}）",
                    status="running",
                    progress=1,
                    risk_level="medium",
                    operator="system",
                    target=schedule.name or schedule.tier,
                    request_json={"tier": schedule.tier, "schedule_id": schedule.id},
                    result_json={"progress": {"total_servers": len(servers), "completed_servers": 0}},
                    created_at=started,
                    started_at=started,
                    updated_at=started,
                )
                job_db.add(job)
                job_db.commit()
                own_job_id = job.id
                log.info("  created job_id=%s", own_job_id)
            finally:
                job_db.close()
        except Exception as exc:
            log.warning("  failed to create OperationJob: %s", exc)
            own_job_id = ""
    job_id = external_job_id or own_job_id

    try:
        # 懒导入避免循环依赖
        from app.services.inspection_center import run_servers_batch_inspection

        timeout_sec = int((schedule.timeout_minutes or 60) * 60)
        merge_security_daily = (
            bool(include_security_daily)
            if include_security_daily is not None
            else bool(getattr(schedule, "include_security_daily", False))
        )
        sec_report_date = str(report_date).strip() if report_date else None
        if merge_security_daily and not sec_report_date:
            try:
                _tz = ZoneInfo(schedule.timezone or "Asia/Shanghai")
            except Exception:
                _tz = ZoneInfo("Asia/Shanghai")
            sec_report_date = datetime.now(_tz).strftime("%Y-%m-%d")
        batch_kwargs = dict(
            server_ids=[s.id for s in servers],
            categories=cat_codes,
            trigger_type=schedule.tier.upper(),  # DAILY / WEEKLY / MONTHLY
            created_by=created_by or f"tier:{schedule.tier}",
            generate_report=False,                # 报告由后续 reporter 异步生成
            concurrency=max(20, int(schedule.concurrency or 20)),
            command_timeout_seconds=min(120, max(10, timeout_sec // max(1, len(cat_codes) or 1))),
            run_timeout_seconds=timeout_sec,
            skip_disabled=True,
            all_servers=False,
            job_id=job_id,
        )
        if merge_security_daily:
            batch_kwargs["include_security_daily"] = True
            batch_kwargs["security_report_date"] = sec_report_date
        batch_result = run_servers_batch_inspection(SessionLocal(), **batch_kwargs)
        security_daily = batch_result.get("security_daily") if merge_security_daily else None
        # batch_result 是 dict（来自 run_servers_batch_inspection）
        # 它返回一个 "runs" 列表（每个 run 一台 server）+ summary
        runs = batch_result.get("runs") or []
        # 取本批次的 issue 列表（汇总所有 run 的 issue）
        all_issues: List[Any] = []
        for r in runs:
            issues = r.get("issues") or []
            all_issues.extend(issues)
        # 计算 score
        score = int(batch_result.get("score") or batch_result.get("avg_score") or 0)
        if not score:
            high = sum(1 for i in all_issues if (getattr(i, "risk_level", "") or "").lower() in ("high", "critical"))
            medium = sum(1 for i in all_issues if (getattr(i, "risk_level", "") or "").lower() == "medium")
            low = sum(1 for i in all_issues if (getattr(i, "risk_level", "") or "").lower() == "low")
            from app.services.inspection_center import _compute_score
            score = _compute_score(high, medium, low, server_count=len(servers))

        severity, reasons = evaluate_thresholds(all_issues, thresholds)

        primary_run_id = runs[0].get("id") if runs else None

        result = {
            "status": "success" if severity != "high" else "high_alert",
            "tier": schedule.tier,
            "run_id": primary_run_id,
            "run_ids": [r.get("id") for r in runs if r.get("id")],
            "score": score,
            "severity": severity,
            "reasons": reasons,
            "server_count": len(servers),
            "category_count": len(cat_codes),
            "issue_count": len(all_issues),
            "started_at": started.isoformat(),
            "finished_at": _utcnow().isoformat(),
        }
        if security_daily is not None:
            result["security_daily"] = security_daily
            result["security_report_date"] = sec_report_date
        # 更新任务中心 job 完成状态
        if own_job_id:
            try:
                job_db = SessionLocal()
                try:
                    job = job_db.query(OperationJob).filter(OperationJob.id == job_id).first()
                    if job:
                        job.status = "success"
                        job.progress = 100
                        job.result_json = {
                            "tier": schedule.tier,
                            "score": score,
                            "severity": severity,
                            "run_ids": [r.get("id") for r in runs if r.get("id")],
                            "server_count": len(servers),
                            "issue_count": len(all_issues),
                            "progress": {
                                "total_servers": len(servers),
                                "completed_servers": len(servers),
                                "current_phase": "finished",
                            },
                        }
                        if security_daily is not None:
                            job.result_json["security_daily"] = security_daily
                        job.finished_at = _utcnow()
                        job.updated_at = _utcnow()
                        job_db.commit()
                finally:
                    job_db.close()
            except Exception as exc:
                log.warning("  failed to update job %s: %s", job_id, exc)

        log.info(
            "  ✓ done severity=%s score=%s issues=%d servers=%d",
            severity, score, len(all_issues), len(servers),
        )
        return result
    except Exception as exc:  # noqa
        log.exception("  ✗ tier failed: %s", exc)
        if own_job_id:
            try:
                job_db = SessionLocal()
                try:
                    job = job_db.query(OperationJob).filter(OperationJob.id == job_id).first()
                    if job:
                        job.status = "failed"
                        job.progress = 100
                        job.error_message = str(exc)
                        job.result_json = {"error": str(exc)}
                        job.finished_at = _utcnow()
                        job.updated_at = _utcnow()
                        job_db.commit()
                finally:
                    job_db.close()
            except Exception:
                pass
        elif external_job_id:
            # 外部统一任务中心的任务由 job_service 标记失败并保留错误信息。
            raise
        return {
            "status": "failed",
            "error": str(exc),
            "started_at": started.isoformat(),
            "finished_at": _utcnow().isoformat(),
        }


# ──────────────────────────────────────────────────────────────────────────
# Worker 循环
# ──────────────────────────────────────────────────────────────────────────

def tick_once() -> List[Dict[str, Any]]:
    """扫描所有 enabled schedule，把 due 的执行一次，返回结果列表。"""
    db = SessionLocal()
    results: List[Dict[str, Any]] = []
    try:
        # 2026-12-17：僵尸 RUNNING 以前只在概览页被顺带回收，后台没有巡检页访问时
        # 永远没人收；这里每轮 tick 主动回收一次（内部有“同域有活跃心跳则不回收”保护）。
        try:
            from app.services.inspection_center import reap_stale_inspection_runs
            reaped = reap_stale_inspection_runs(db)
            if reaped:
                log.warning("  reaped %d stale inspection run(s)", len(reaped))
        except Exception:
            db.rollback()
            log.exception("  stale inspection run reaper failed")
        # 0) 缺 croniter 时绝不执行任何 tier：以前的每小时兜底路径曾放大成全量巡检风暴。
        if croniter is None:
            log.error("  croniter 未安装，跳过全部 tier 调度（不会降级为每小时执行）")
            return results
        now = _utcnow()
        schedules = db.execute(
            select(InspectionTierSchedule).where(InspectionTierSchedule.enabled == True)  # noqa: E712
        ).scalars().all()
        for sch in schedules:
            # 1) 第一次执行：next_run_at 为空 → 算一次
            if not sch.next_run_at:
                sch.next_run_at = compute_next_run_at(sch.cron_expression, base=now, tz_name=sch.timezone)
                db.commit()
            # 1.5) 算不出下一次时间（缺 croniter / cron 或时区非法）→ 跳过，不能当作到期执行
            if not sch.next_run_at:
                continue
            # 2) 未到期：跳过
            if sch.next_run_at and sch.next_run_at > now:
                continue
            # 3) 需审批且从未跑过：跳过（等 UI/工具审批解锁）
            if sch.require_approval and not sch.last_run_at:
                log.info("  ⏸ %s requires approval before first run, skip", sch.name)
                continue
            # 4) 执行
            result = execute_tier(sch)
            # 5) 更新 last_* 与 next_run_at
            sch.last_run_at = _utcnow()
            sch.last_status = result.get("status")
            sch.last_error = result.get("error")
            sch.last_run_id = result.get("run_id")
            sch.next_run_at = compute_next_run_at(sch.cron_expression, base=sch.last_run_at, tz_name=sch.timezone)
            db.commit()
            results.append(result)
    finally:
        db.close()
    return results


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s | %(message)s",
    )
    p = argparse.ArgumentParser()
    p.add_argument("--loop", action="store_true", help="run as a long-lived worker (poll every 30s)")
    p.add_argument("--once", action="store_true", help="run a single tick and exit")
    p.add_argument("--interval", type=int, default=30, help="poll interval in seconds (default 30)")
    args = p.parse_args()
    if not (args.loop or args.once):
        args.once = True
    if args.once:
        results = tick_once()
        print(json.dumps(results, ensure_ascii=False, indent=2, default=str))
        return 0
    log.info("starting inspection tier dispatcher (loop mode, interval=%ds)", args.interval)
    while True:
        try:
            results = tick_once()
            if results:
                log.info("tick: %d tier(s) executed", len(results))
        except Exception as exc:  # noqa
            log.exception("tick error: %s", exc)
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
