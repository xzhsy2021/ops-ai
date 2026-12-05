"""为 transaction / system 服务声明 trace 环境开关（env_flags）。

需求（2026-09-24）：部分服务的更新/启动命令需要按次设置容器创建期变量
（transaction → TRANSACTION_TRACE，system → SYSTEM_TRACE），默认不带（=false）。

env_flags 是**声明性**元数据（记录该服务支持哪些开关及默认值），命令生成器
不会自动注入；实际传值走：
- MCP 工具 ops.update_service_runtime / ops.start_service 的 env 参数；
- 审批链 ops.approval.prepare_service_control 的 action_parameters.env；
- 执行计划 SERVICE_CONTROL 步骤 parameters.env；
- 发布步骤 docker_compose_update 的 step config / 部署变量 env。

用法：python scripts/set_trace_env_flags.py [--apply]（默认 dry-run）
NAS：docker cp 本脚本到容器 /app/scripts/ 后同样执行（PYTHONPATH=/app）。
"""
import os
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

APPLY = "--apply" in sys.argv

from app.db.base import SessionLocal
from app.db.models import Service

FLAGS = {
    "transaction": {"TRANSACTION_TRACE": "false"},
    "system": {"SYSTEM_TRACE": "false"},
}

db = SessionLocal()
changes = []
for name, flags in FLAGS.items():
    svc = db.query(Service).filter_by(system_name="crypto-trader", name=name).first()
    if not svc:
        changes.append(f"[跳过] {name} 不存在")
        continue
    tv = dict(svc.template_variables or {})
    cur = tv.get("env_flags") or {}
    if cur.get(name.upper() + "_TRACE") == "false" and set(cur) == set(flags):
        changes.append(f"[跳过] {name} env_flags 已正确: {cur}")
        continue
    merged = dict(cur)
    merged.update(flags)
    tv["env_flags"] = merged
    svc.template_variables = tv
    changes.append(f"[设置] {name}: env_flags={merged}")

print("=" * 60)
print("模式: " + ("APPLY（写库）" if APPLY else "DRY-RUN（预览，不写库）"))
print("=" * 60)
for c in changes:
    print("  " + c)

if APPLY:
    db.commit()
    print()
    print("已写库。核验：")
    for name in FLAGS:
        svc = db.query(Service).filter_by(system_name="crypto-trader", name=name).first()
        tv = dict(svc.template_variables or {}) if svc else {}
        print(f"  {name}: env_flags={tv.get('env_flags')}")
else:
    db.rollback()
