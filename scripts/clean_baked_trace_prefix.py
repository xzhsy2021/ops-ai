"""清理 update_command 里硬编码的 trace 前缀（2026-09-24）。

背景：env 按次开关上线前，system / transaction（NAS）的 update_command 把
SYSTEM_TRACE=true / TRANSACTION_TRACE=true 手工写死在 up 段（每次更新恒 true）。
现在 env 走按次参数（复合命令用 export 前缀覆盖全段），配置里的硬编码必须移除，
否则按次传值与硬编码冲突（up 段会同时收到两个来源）。

处理规则（幂等）：
- 移除 update_command 中紧邻 docker compose 的 SYSTEM_TRACE=/TRANSACTION_TRACE= 前缀；
- 移除开头冗余的 `cd <compose_dir> && `（执行器已自动包 cd）；
- 多余空白规整为单空格。

用法：python scripts/clean_baked_trace_prefix.py [--apply]（默认 dry-run）
NAS：docker cp 到容器 /app/scripts/ 后同样执行（PYTHONPATH=/app）。
"""
import os
import re
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

APPLY = "--apply" in sys.argv

from app.db.base import SessionLocal
from app.db.models import Service

BAKED = re.compile(r"\b(TRANSACTION_TRACE|SYSTEM_TRACE)=[^\s&|;]+\s+(?=docker compose)")
LEADING_CD = re.compile(r"^\s*cd\s+\S+\s*&&\s+")

db = SessionLocal()
changes = []
for s in db.query(Service).all():
    tv = dict(s.template_variables or {})
    cmd = tv.get("update_command")
    if not isinstance(cmd, str) or not cmd.strip():
        continue
    new = BAKED.sub("", cmd)
    new = LEADING_CD.sub("", new)
    new = re.sub(r"\s+", " ", new).strip()
    if new == cmd:
        continue
    changes.append((f"{s.system_name}/{s.name}", cmd, new))
    tv["update_command"] = new
    s.template_variables = tv

print("=" * 70)
print("模式: " + ("APPLY（写库）" if APPLY else "DRY-RUN（预览，不写库）"))
print("=" * 70)
for name, old, new in changes:
    print(f"[{name}]")
    print(f"  旧: {old}")
    print(f"  新: {new}")
if not changes:
    print("  （无需变更）")

if APPLY and changes:
    db.commit()
    print()
    print("已写库。核验：")
    for s in db.query(Service).all():
        tv = dict(s.template_variables or {})
        cmd = tv.get("update_command")
        if isinstance(cmd, str) and ("TRACE" in cmd):
            print(f"  [残留!] {s.system_name}/{s.name}: {cmd}")
    print("  核验完成（无输出即无残留）")
else:
    db.rollback()
