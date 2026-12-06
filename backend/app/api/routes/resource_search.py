from __future__ import annotations

from fastapi import APIRouter, Body, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.net_safety import get_client_ip
from app.core.permissions import TASK_READ, TASK_RUN, TASK_WRITE
from app.db.session import get_db
from app.schemas.resource_search import (
    ResourceSearchRe0CheckinIn,
    ResourceSearchSourceCheckinOut,
    ResourceSearchSourceListOut,
    ResourceSearchSourceUpdateIn,
)
from app.services import audit
from app.services.resource_search import (
    checkin_juying_source,
    checkin_re0_source,
    get_juying_checkin_stats,
    list_sources,
    probe_resource_search_health,
    update_source,
)


router = APIRouter()


@router.get("/health", dependencies=[Depends(require_permissions(TASK_READ))])
def get_resource_search_health(
    force: bool = Query(False),
    db: Session = Depends(get_db),
) -> dict:
    """R2-37 / P2: 逐源探活资源搜索渠道并返回连通状态、延迟与熔断冷却状态。"""
    return probe_resource_search_health(db, force=force)


@router.get("/sources", response_model=ResourceSearchSourceListOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_resource_search_sources(db: Session = Depends(get_db)) -> ResourceSearchSourceListOut:
    return ResourceSearchSourceListOut(sources=list_sources(db))


@router.patch("/sources/{key}", response_model=ResourceSearchSourceListOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def patch_resource_search_source(
    request: Request,
    key: str,
    payload: ResourceSearchSourceUpdateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ResourceSearchSourceListOut:
    row = update_source(db, key=key, payload=payload.model_dump(exclude_unset=True))
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="resource_search.source.update",
        target_type="resource_search_source",
        target_id=str(row.key),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return ResourceSearchSourceListOut(sources=list_sources(db))


@router.post(
    "/sources/juying/checkin",
    response_model=ResourceSearchSourceCheckinOut,
    dependencies=[Depends(require_permissions(TASK_RUN))],
)
def post_juying_checkin(
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ResourceSearchSourceCheckinOut:
    """触发聚影（jying.top）每日签到。"""
    res = checkin_juying_source(db, trigger="manual")
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="resource_search.juying.checkin",
        target_type="resource_search_source",
        target_id="juying",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok")),
        detail=str(res.get("message") or "")[:300],
    )
    db.commit()
    return ResourceSearchSourceCheckinOut(**res)


@router.get(
    "/sources/juying/checkin-stats",
    response_model=ResourceSearchSourceCheckinOut,
    dependencies=[Depends(require_permissions(TASK_READ))],
)
def get_juying_checkin_stats_route(db: Session = Depends(get_db)) -> ResourceSearchSourceCheckinOut:
    """查询聚影（jying.top）今日签到状态与累计签到天数。"""
    return ResourceSearchSourceCheckinOut(**get_juying_checkin_stats(db))


@router.post(
    "/sources/re0/checkin",
    response_model=ResourceSearchSourceCheckinOut,
    dependencies=[Depends(require_permissions(TASK_RUN))],
)
def post_re0_checkin(
    request: Request,
    payload: ResourceSearchRe0CheckinIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ResourceSearchSourceCheckinOut:
    """触发 RE0 / 影巢（re0.me）每日签到或赌狗签到。"""
    res = checkin_re0_source(db, trigger="manual", is_gambler=(payload.is_gambler if payload else None))
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="resource_search.re0.checkin",
        target_type="resource_search_source",
        target_id="re0",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok")),
        detail=str(res.get("message") or "")[:300],
    )
    db.commit()
    return ResourceSearchSourceCheckinOut(**res)


class TgUserSearchTestIn(BaseModel):
    keyword: str = Field(min_length=1, max_length=120)
    limit: int = Field(default=15, ge=1, le=50)
    scope: str | None = Field(default=None, max_length=32)


@router.post("/sources/tg_user/test", dependencies=[Depends(require_permissions(TASK_RUN))])
def post_tg_user_search_test(
    payload: TgUserSearchTestIn,
) -> dict:
    """v2.50.0 (UX-08): 在设置页即时测试 Telegram 个人号频道关键词检索（短会话隔离，不持 Depends(get_db) 跨 MTProto I/O）。"""
    from app.services.resource_search import test_tg_user_search_for_api

    return test_tg_user_search_for_api(
        keyword=payload.keyword,
        limit=int(payload.limit or 15),
        scope=payload.scope,
    )

