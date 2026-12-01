"""302 播放遥测记录 API（挂载在 `/api/playback`）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Query
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.errors import forbidden
from app.core.permissions import TASK_READ, TASK_WRITE
from app.db.session import get_db
from app.schemas.playback import (
    PlaybackAccelConfigIn,
    PlaybackAccelConfigOut,
    PlaybackRecordCreateIn,
    PlaybackRecordListOut,
    PlaybackRecordOut,
    PlaybackSessionListOut,
    PlaybackSessionOut,
    PlaybackStatsOut,
)
from app.services import playback_accel, playback_collector
from app.services import playback_records as service

router = APIRouter()


@router.get("/records", response_model=PlaybackRecordListOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_records(
    route: str | None = None,
    drive: str | None = None,
    cache_hit: bool | None = None,
    only_errors: bool = False,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    playback_collector.maybe_ingest_playback_log_file(db)
    data = service.list_playback_records(
        db,
        route=route,
        drive=drive,
        cache_hit=cache_hit,
        only_errors=only_errors,
        page=page,
        page_size=page_size,
    )
    return PlaybackRecordListOut(
        total=data["total"],
        page=data["page"],
        page_size=data["page_size"],
        items=[PlaybackRecordOut.model_validate(r) for r in data["items"]],
    )


@router.post("/records", response_model=PlaybackRecordOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_record(
    payload: PlaybackRecordCreateIn,
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    row = service.create_playback_record(db, payload.model_dump())
    db.commit()
    db.refresh(row)
    return PlaybackRecordOut.model_validate(row)


@router.post("/records/batch", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_records_batch(
    payload: list[PlaybackRecordCreateIn] = Body(..., max_length=1000),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    for item in payload:
        service.create_playback_record(db, item.model_dump())
    db.commit()
    return {"ok": True, "inserted": len(payload)}


@router.get("/stats", response_model=PlaybackStatsOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_stats(
    hours: int = Query(default=24, ge=1, le=2160),
    top_n: int = Query(default=10, ge=1, le=100),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    playback_collector.maybe_ingest_playback_log_file(db)
    return PlaybackStatsOut(**service.get_playback_stats(db, hours=hours, top_n=top_n))


@router.get("/analytics", response_model=PlaybackStatsOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_analytics(
    hours: int = Query(default=168, ge=1, le=2160),
    top_n: int = Query(default=10, ge=1, le=100),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """趋势与热点分析（与 /stats 共享聚合器，默认 7 天窗口）。"""
    playback_collector.maybe_ingest_playback_log_file(db)
    return PlaybackStatsOut(**service.get_playback_stats(db, hours=hours, top_n=top_n))


@router.delete("/records/purge", dependencies=[Depends(require_permissions(TASK_WRITE))])
def purge_records(
    retention_days: int = 30,
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    deleted = service.purge_old_records(db, retention_days=retention_days)
    db.commit()
    return {"ok": True, "deleted": deleted}


@router.post("/ingest", dependencies=[Depends(require_permissions(TASK_WRITE))])
def ingest_dl302_logs(
    payload: dict[str, Any] | None = Body(default=None),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """增量采集服务端配置的 302/nginx 日志文件，或直接接收推送的日志行/JSON 列表写入 playback_records。"""
    body = payload or {}
    lines = body.get("lines")
    if isinstance(lines, list) and lines:
        res = playback_collector.ingest_playback_entries(db, lines)
        db.commit()
        return {"ok": True, **res}
    if body.get("log_path"):
        raise forbidden("PLAYBACK_LOG_PATH_FORBIDDEN", "禁止通过接口指定任意本地日志路径，请通过服务端环境变量 DL302_PLAYBACK_LOG_PATH 配置")
    res = playback_collector.ingest_playback_log_file(db)
    db.commit()
    return res


@router.get("/sessions", response_model=PlaybackSessionListOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_playback_sessions(
    drive: str | None = None,
    only_errors: bool = False,
    hours: int = Query(default=168, ge=1, le=2160),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=30, ge=1, le=100),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """F-053 + L4: 按会话聚合后的 STRM 播放申请日志（1 次播放=1 行）。"""
    playback_collector.maybe_ingest_playback_log_file(db)
    data = service.list_playback_sessions(
        db,
        drive=drive,
        only_errors=only_errors,
        hours=hours,
        page=page,
        page_size=page_size,
    )
    return PlaybackSessionListOut(
        total=data["total"],
        page=data["page"],
        page_size=data["page_size"],
        items=[PlaybackSessionOut(**item) for item in data["items"]],
    )


@router.get("/accel-config", response_model=PlaybackAccelConfigOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_accel_config(
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """F-054: 获取播放加速（片头首段缓存 + Nginx 零缓冲直通）配置。"""
    return PlaybackAccelConfigOut(**playback_accel.load_accel_config(db))


@router.put("/accel-config", response_model=PlaybackAccelConfigOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def put_accel_config(
    payload: PlaybackAccelConfigIn,
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """F-054: 保存播放加速参数配置。"""
    cfg = playback_accel.save_accel_config(db, payload.model_dump(exclude_none=True))
    db.commit()
    return PlaybackAccelConfigOut(**cfg)


@router.get("/stream-cache-stats", dependencies=[Depends(require_permissions(TASK_READ))])
def get_stream_cache_stats(
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """F-054: 查询片头首段 LRU 缓存命中率与磁盘占用。"""
    cfg = playback_accel.load_accel_config(db)
    return {"config": cfg, **playback_accel.get_cache_stats()}


@router.post("/stream-cache/clear", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_clear_stream_cache(
    current: CurrentUser = Depends(get_current_user),
):
    """F-054: 清空本地片头首段缓存目录。"""
    return {"ok": True, **playback_accel.clear_head_cache()}


@router.get("/quality-summary", dependencies=[Depends(require_permissions(TASK_READ))])
def get_quality_summary(
    hours: str = Query(default="24", description="时间窗口，如 24 / 7d / 168"),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
) -> dict[str, Any]:
    """T7: 播放质量回流汇总（按作品聚合播放数、4xx/5xx 失败、error_stage、avg_ttfb_ms、缓存命中率与转码占比）。"""
    playback_collector.maybe_ingest_playback_log_file(db)
    return service.get_playback_quality_summary(db, hours=hours)


@router.get("/quality/top", dependencies=[Depends(require_permissions(TASK_READ))])
def get_quality_top(
    kind: str = Query(default="error", pattern="^(error|slow)$"),
    limit: int = Query(default=20, ge=1, le=100),
    hours: str = Query(default="24", description="时间窗口，如 24 / 7d / 168"),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
) -> dict[str, Any]:
    """T7: 播放质量异常/慢响应 Top 榜单（支持前端一键去换链）。"""
    playback_collector.maybe_ingest_playback_log_file(db)
    return service.get_playback_quality_top(db, kind=kind, limit=limit, hours=hours)
