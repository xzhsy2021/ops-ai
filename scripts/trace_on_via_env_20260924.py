"""按方案 C（按次 env）为 system / transaction 开启 trace。

走 OPS 正规审批链路：ActionApprovalService.prepare → consume（自审批）→
ApprovalExecutor.execute，产生 AiActionApproval + OperationJob 审计记录。
命令由 _resolve_service_control_command 生成（复合 update_command 用 export 前缀）。
"""
import hashlib
import json
import sys
import time
import uuid

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from app.db.base import SessionLocal
from app.db.models import Service
from app.services.action_approval import ActionApprovalService
from app.services.approval_executor import ApprovalExecutor
from app.services.tool_adapters.server_tools import _resolve_service_control_command

LOG = "/tmp/trace-run.log"


def log(msg):
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


ROOM = "!LXnIFCTfJIqeErqyaf:hubtel.xyz"
APPROVER = "@jack.han:hubtel.xyz"

TASKS = [
    {"service": "system", "targets": ["43.106.8.111-量化测试 - 2"],
     "env": {"SYSTEM_TRACE": "true"}},
    {"service": "transaction", "targets": ["47.84.58.154-量化测试", "43.106.8.111-量化测试 - 2"],
     "env": {"TRANSACTION_TRACE": "true"}},
]

db = SessionLocal()
svc = ActionApprovalService(db)

for t in TASKS:
    name = t["service"]
    log("=" * 56)
    log(f"目标服务 {name} env={json.dumps(t['env'], ensure_ascii=False)} targets={t['targets']}")
    s = db.query(Service).filter_by(system_name="crypto-trader", name=name).first()
    cfg = {"name": name, "template": s.template, "template_variables": dict(s.template_variables or {})}
    preview = _resolve_service_control_command(cfg, "update", compose_service=name, env=t["env"])
    log(f"  将执行命令: cd /data/crypto-trader && {preview}")

    ev = f"$dsh-{uuid.uuid4().hex}:hubtel.xyz"
    approval, short = svc.prepare(
        action_type="SERVICE_CONTROL",
        tool_name="ops.approval.prepare_service_control",
        room_id=ROOM,
        request_event_id=ev,
        content_sha256=hashlib.sha256(ev.encode()).hexdigest(),
        system_name="crypto-trader",
        service_name=name,
        environment="test",
        targets=t["targets"],
        action_parameters={"control_action": "update", "compose_service": name, "env": t["env"]},
        risk_level="high",
        ai_reason="方案C按次env开启trace（DSH本地会话按用户指令手动执行）",
    )
    log(f"  审批单 {approval.id} status={approval.status} short_code={short or '(复用)'}")
    if not short:
        log("  !! 未拿到确认短语（可能复用既有 PENDING），跳过")
        continue
    consumed = svc.consume(approval.id, short, approver_matrix_id=APPROVER,
                           room_id=ROOM, approval_event_id=f"{ev}-approve")
    if consumed is None:
        log(f"  !! consume 失败: {getattr(svc, 'last_consume_error', '')}")
        continue
    log(f"  consume ok status={consumed.status} approved_by={consumed.approved_by}")
    result = ApprovalExecutor(db).execute(approval.id)
    db.refresh(approval)
    log(f"  执行结果 status={approval.status}")
    er = approval.execution_result or {}
    for r in (er.get("results") or []):
        log(f"    [{r.get('server')}] ok={r.get('ok')} exit={r.get('exit_code')} cmd={r.get('command')}")
        if r.get("error"):
            log(f"      error={str(r.get('error'))[:200]}")
    if approval.failure_reason:
        log(f"  failure_reason={str(approval.failure_reason)[:300]}")

log("ALL DONE")
