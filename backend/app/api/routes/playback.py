"""302 播放遥测记录 API（挂载在 `/api/playback`）。"""

from __future__ import annotations

import inspect
import json
import logging
from typing import Any

from fastapi import APIRouter, Body, Depends, Query, Request
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

from app.core.deps import (
    CurrentUser,
    get_current_user,
    get_current_user_scoped,
    require_permissions,
    require_permissions_scoped,
)
from app.core.errors import bad_request, forbidden
from app.core.permissions import TASK_READ, TASK_WRITE
from app.core.net_safety import get_client_ip, mask_secrets
from app.db.session import get_db, session_scope
from app.schemas.playback import (
    PlaybackAccelConfigIn,
    PlaybackAccelConfigOut,
    PlaybackFirstPlayConfigIn,
    PlaybackFirstPlayConfigOut,
    PlaybackRecordCreateIn,
    PlaybackRecordListOut,
    PlaybackRecordOut,
    PlaybackSessionListOut,
    PlaybackSessionOut,
    PlaybackStatsOut,
)
from app.services import audit, core_client, mediainfo_sync, playback_collector, playback_config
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
    return PlaybackAccelConfigOut(**playback_config.load_accel_config(db))


@router.put("/accel-config", response_model=PlaybackAccelConfigOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def put_accel_config(
    payload: PlaybackAccelConfigIn,
    request: Request,
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """F-054 / v2.60.3: 保存播放加速参数配置并记审计日志。"""
    before = playback_config.load_accel_config(db)
    cfg = playback_config.save_accel_config(db, payload.model_dump(exclude_none=True))
    audit.audit_log(
        db,
        actor=current.user,
        action="playback.accel_config.update",
        summary=(
            f"更新播放片头加速配置（片头缓存={'开' if cfg.get('head_cache_enabled') else '关'}，"
            f"单文件={cfg.get('head_cache_mb_per_file')}MB，总上限={cfg.get('head_cache_max_total_mb')}MB，"
            f"并发预取={cfg.get('prefetch_chunks')}）"
        ),
        target_type="system_config",
        target_id=playback_config.ACCEL_CONFIG_KEY,
        target_name="播放片头加速配置",
        detail=json.dumps({"before": before, "after": cfg}, ensure_ascii=False),
        ip=get_client_ip(request),
    )
    db.commit()
    try:
        from app.services.playback_sync import is_control_with_split_playback, notify_playback_sync

        # R3-3: 单进程下直接刷新本进程缓存（不反向清空），双进程/外部核心仅轻量失效远端 accel 缓存
        if is_control_with_split_playback():
            notify_playback_sync(accel_only=True)
        elif core_client.get_core_mode() == "external":
            core_client.notify_core_sync(accel_only=True)
        else:
            core_client.update_local_accel_config_cache(cfg)
    except Exception as exc:
        logger.debug("put_accel_config notify_playback_sync skipped: %s", exc)
    return PlaybackAccelConfigOut(**cfg)


@router.get("/first-play-config", response_model=PlaybackFirstPlayConfigOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_first_play_config(
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """v2.60.0: 获取首播秒开 / 新入库自动增量 MediaInfo 预探测配置。"""
    return PlaybackFirstPlayConfigOut(**mediainfo_sync.load_playback_first_play_config(db))


@router.put("/first-play-config", response_model=PlaybackFirstPlayConfigOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def put_first_play_config(
    payload: PlaybackFirstPlayConfigIn,
    request: Request,
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """v2.60.0: 保存首播秒开 / 新入库自动增量 MediaInfo 预探测配置（严格校验，非法参数返回 400 并记录审计日志）。"""
    before = mediainfo_sync.load_playback_first_play_config(db)
    raw_patch = payload.model_dump(exclude_unset=True)
    try:
        cfg = mediainfo_sync.save_playback_first_play_config(db, raw_patch)
    except ValueError as exc:
        raise bad_request("PLAYBACK_FIRST_PLAY_CONFIG_INVALID", str(exc)) from exc
    audit.audit_log(
        db,
        actor=current.user,
        action="playback.first_play_config.update",
        summary=f"更新首播秒开 MediaInfo 预探测配置（启用={'开' if cfg.get('mediainfo_preprobe_enabled') else '关'}，侧车={'开' if cfg.get('write_sidecar_json') else '关'}）",
        target_type="system_config",
        target_id=mediainfo_sync.PLAYBACK_FIRST_PLAY_CONFIG_KEY,
        target_name="首播秒开与 MediaInfo 预探测配置",
        detail=json.dumps({"before": before, "after": cfg}, ensure_ascii=False),
        ip=get_client_ip(request),
    )
    db.commit()
    return PlaybackFirstPlayConfigOut(**cfg)


@router.get("/stream-cache-stats", dependencies=[Depends(require_permissions_scoped(TASK_READ))])
def get_stream_cache_stats(
    current: CurrentUser = Depends(get_current_user_scoped),
):
    """F-054 / v2.60.3 / v2.61.0: 查询片头首段 LRU 缓存命中率、磁盘占用与 :8097 反代指标（短会话释放 DB 后探测 Core，absent/不可达绝不伪造全零指标）。"""
    from app.services.playback_sync import fetch_playback_stats_snapshot, is_control_with_split_playback

    with session_scope(auto_commit=False) as db:
        cfg = playback_config.load_accel_config(db)

    if is_control_with_split_playback():
        snap = fetch_playback_stats_snapshot(timeout=1.5)
    else:
        snap = core_client.fetch_core_stats(timeout=1.5)

    stats_source = str(snap.get("source") or "unreachable") if isinstance(snap, dict) else "unreachable"
    if stats_source == "absent":
        return {
            "ok": False,
            "config": cfg,
            "files": None,
            "total_bytes": None,
            "cached_files": None,
            "cached_bytes": None,
            "cached_mb": None,
            "hits": None,
            "misses": None,
            "hit_rate": None,
            "reverse_proxy_metrics": None,
            "stats_source": "absent",
            "stats_error": "CORE_ENGINE_UNAVAILABLE",
        }
    remote_head = snap.get("head_cache") if isinstance(snap, dict) and isinstance(snap.get("head_cache"), dict) else None
    remote_rp_metrics = (
        snap.get("reverse_proxy_metrics")
        if isinstance(snap, dict) and isinstance(snap.get("reverse_proxy_metrics"), dict)
        else None
    )
    if remote_rp_metrics is None and isinstance(snap, dict) and isinstance(snap.get("reverse_proxy"), dict):
        rp_m = snap["reverse_proxy"].get("metrics")
        if isinstance(rp_m, dict):
            remote_rp_metrics = rp_m
    if stats_source == "unreachable" or remote_head is None:
        raw_err = (
            str(snap.get("error") or "playback_process_unreachable")
            if isinstance(snap, dict)
            else "playback_process_unreachable"
        )
        return {
            "ok": False,
            "config": cfg,
            "files": None,
            "total_bytes": None,
            "cached_files": None,
            "cached_bytes": None,
            "cached_mb": None,
            "hits": None,
            "misses": None,
            "hit_rate": None,
            "reverse_proxy_metrics": None,
            "stats_source": "unreachable",
            "stats_error": mask_secrets(raw_err)[:160],
        }
    return {
        **dict(remote_head),
        "config": cfg,
        "reverse_proxy_metrics": dict(remote_rp_metrics) if remote_rp_metrics is not None else {},
        "stats_source": stats_source,
    }


@router.post("/stream-cache/clear", dependencies=[Depends(require_permissions_scoped(TASK_WRITE))])
def post_clear_stream_cache(
    request: Request,
    current: CurrentUser = Depends(get_current_user_scoped),
):
    """F-054 / v2.60.3 / v2.61.0: 清空 Tier-1 内存范围缓存与 Tier-2 磁盘片头缓存（双进程同步 :8001，absent 抛 503 CORE_ENGINE_UNAVAILABLE）。"""
    from app.services.playback_sync import is_control_with_split_playback, notify_playback_sync

    if core_client.get_core_mode() == "absent":
        core_client.require_core_available("播放片头缓存清理")

    result_payload: dict[str, Any]
    if is_control_with_split_playback():
        sig = inspect.signature(notify_playback_sync)
        if "return_detail" in sig.parameters:
            sync_res = notify_playback_sync(clear_head_cache=True, return_detail=True)
        else:
            sync_res = notify_playback_sync(clear_head_cache=True)

        if isinstance(sync_res, dict) and sync_res.get("ok") and isinstance(sync_res.get("head_cache_cleared"), dict):
            hc = dict(sync_res["head_cache_cleared"])
            local_ram = core_client.clear_local_stream_ram_cache()
            result_payload = {
                "ok": True,
                "removed_files": int(hc.get("removed_files") or 0),
                "freed_bytes": int(hc.get("freed_bytes") or 0),
                "ram_cleared": int(hc.get("ram_cleared") or 0) + local_ram,
                "scope": "playback_process",
            }
        elif sync_res is True:
            local_ram = core_client.clear_local_stream_ram_cache()
            disk_res = core_client.clear_local_head_disk_cache()
            result_payload = {
                "ok": True,
                "removed_files": int(disk_res.get("removed_files") or 0),
                "freed_bytes": int(disk_res.get("freed_bytes") or 0),
                "ram_cleared": local_ram,
                "scope": "playback_process",
            }
        else:
            # :8001 不可达时降级本地清盘并附带 sync_warning
            local_ram = core_client.clear_local_stream_ram_cache()
            disk_res = core_client.clear_local_head_disk_cache()
            raw_err = str(sync_res.get("error") or "playback_process_unreachable") if isinstance(sync_res, dict) else "playback_process_unreachable"
            result_payload = {
                "ok": True,
                "removed_files": int(disk_res.get("removed_files") or 0),
                "freed_bytes": int(disk_res.get("freed_bytes") or 0),
                "ram_cleared": local_ram,
                "scope": "local_fallback",
                "sync_warning": f"播放进程 :8001 同步清理失败（已降级本地清盘）：{mask_secrets(raw_err)[:120]}",
            }
    else:
        result_payload = core_client.clear_stream_cache()

    with session_scope() as db:
        audit.audit_log(
            db,
            actor=current.user,
            action="playback.stream_cache.clear",
            summary=(
                f"清空播放片头与内存缓存（删除文件 {result_payload['removed_files']} 个，"
                f"释放 {result_payload['freed_bytes']} B，内存条目 {result_payload['ram_cleared']} 条）"
            ),
            target_type="playback_cache",
            target_id="stream_head_cache",
            target_name="片头首段与内存范围缓存",
            detail=json.dumps(result_payload, ensure_ascii=False),
            ip=get_client_ip(request),
        )
    return result_payload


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
