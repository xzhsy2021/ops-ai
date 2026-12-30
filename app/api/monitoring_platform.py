"""资源监控平台（ssr.attahub.com）只读接入 API。

接口只暴露平台最新快照的归一化指标与按 OPS 阈值的评估结果；
不写 InspectionRun / InspectionIssue，不修改任何巡检调度。
映射是显式的：POST/PUT 设置某台 OPS 服务器 -> 平台 alias，存到
servers.metadata_json.monitor_alias（管理员权限 + 审计）。
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.helpers import api_response, audit
from app.core.auth_v2 import require_admin, require_auth
from app.db import get_db
from app.services import monitoring_platform as svc

router = APIRouter(prefix="/api/v2/monitoring", tags=["资源监控平台"])


class MappingPayload(BaseModel):
    alias: Optional[str] = Field(default=None, description="平台 alias；null/空字符串表示清除映射")


@router.get("/overview")
def overview(request: Request, db: Session = Depends(get_db)):
    require_auth(request, db)
    return api_response(data=svc.overview(db))


@router.get("/servers")
def servers(request: Request, db: Session = Depends(get_db)):
    require_auth(request, db)
    try:
        data = svc.servers_report(db)
    except svc.MonitoringPlatformError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return api_response(data=data)


@router.put("/servers/{name}/mapping")
def update_mapping(name: str, payload: MappingPayload, request: Request, db: Session = Depends(get_db)):
    user = require_admin(request, db)
    try:
        result = svc.set_server_mapping(db, name, payload.alias, username=user.get("username"))
    except svc.MonitoringServerNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except svc.MonitoringAliasNotFound as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except svc.MonitoringAliasConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except svc.MonitoringPlatformError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    audit(
        "monitoring.mapping.update",
        "server",
        name,
        f"user={user.get('username')} alias={result.get('monitor_alias')} previous={result.get('previous_monitor_alias')}",
    )
    return api_response(data=result, message="monitoring mapping updated")
