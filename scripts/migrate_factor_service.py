"""crypto-trader factor 服务注册（2026-09-23）。

现实变化：量化测试环境服务器2（cc-test2 / 43.106.8.111）的
/data/crypto-trader/docker-compose.yml 新增 factor 服务（因子运行器），
容器 crypto-trader-factor-1 已在运行（image: .../crypto-trader-dev/factor:latest）。

变更内容：
1. 新增 Service（factor）：template=docker_compose，
   compose_file=docker-compose.yml，compose_service=factor，
   servers_by_env.test=[43.106.8.111-量化测试 - 2]
2. 不改动其他服务与环境（test 环境已含 test2，无需修改）。

用法：python scripts/migrate_factor_service.py [--apply]（默认 dry-run）
NAS 侧：容器内执行（同构逻辑见 fnos-migration/nas-add-factor-service.py）。
"""
import sys
import json

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, r"D:\\code\\ops-ai")

import os


def _env(n):
    for line in open(r"D:\\code\\ops-ai\\.env", encoding="utf-8"):
        line = line.strip()
        if line.startswith(n + "="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


os.environ.setdefault("APPROVAL_SIGNING_KEY", _env("APPROVAL_SIGNING_KEY"))

APPLY = "--apply" in sys.argv

from app.db.base import SessionLocal
from app.db.models import Service

TEST2 = "43.106.8.111-量化测试 - 2"

FACTOR_TV = {
    "compose_dir": "/data/crypto-trader",
    "compose_file": "docker-compose.yml",
    "wait_after_up": 10,
    "log_tail_lines": 30,
    "compose_service": "factor",
    "servers_by_env": {"test": [TEST2]},
}

db = SessionLocal()
changes = []

exists = db.query(Service).filter_by(system_name="crypto-trader", name="factor").first()
if exists:
    tv = dict(exists.template_variables or {})
    needs_update = (
        exists.template != "docker_compose"
        or tv.get("compose_service") != "factor"
        or tv.get("compose_file") != "docker-compose.yml"
        or (tv.get("servers_by_env") or {}).get("test") != [TEST2]
    )
    if needs_update:
        exists.template = "docker_compose"
        exists.template_variables = FACTOR_TV
        changes.append("[修正] factor 已存在，按新配置覆盖（compose_service=factor, test=[量化测试 - 2]）")
    else:
        changes.append("[跳过] factor 已存在且配置一致")
else:
    db.add(Service(
        system_name="crypto-trader",
        name="factor",
        display_name="crypto-trader factor 因子服务",
        template="docker_compose",
        template_variables=FACTOR_TV,
    ))
    changes.append("[新增] factor: docker_compose, compose_service=factor, compose_file=docker-compose.yml, servers_by_env.test=[量化测试 - 2]")

print("=" * 60)
print("模式: " + ("APPLY（写库）" if APPLY else "DRY-RUN（预览，不写库）"))
print("=" * 60)
for c in changes:
    print("  " + c)

if APPLY:
    db.commit()
    print()
    print("已写库。核验：")
    for s in db.query(Service).filter_by(system_name="crypto-trader").order_by(Service.name).all():
        tv = s.template_variables or {}
        sbe = tv.get("servers_by_env") or {}
        cs = tv.get("compose_service") or "-"
        print("  %-24s %-22s compose_service=%-16s test=%s" % (s.name, s.template, cs, json.dumps(sbe.get("test"), ensure_ascii=False)))
else:
    db.rollback()
    print()
    print("预览无误后执行: python scripts/migrate_factor_service.py --apply")
