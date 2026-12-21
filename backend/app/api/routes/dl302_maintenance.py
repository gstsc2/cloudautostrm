"""STRM maintenance, periodic probes and CAS automation routes."""
from __future__ import annotations

import logging
from typing import Literal

from fastapi import APIRouter, Body, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user_scoped, require_permissions_scoped
from app.core.net_safety import get_client_ip
from app.core.permissions import DRIVE_ACCOUNT_WRITE, TASK_READ, TASK_WRITE
from app.db.session import get_db
from app.schemas.dl302_cas import CasAutomationConfigIn, CasAutomationRunIn
from app.services import audit, pro_engine_bridge

router = APIRouter()
logger = logging.getLogger(__name__)
_CAS_AUTO_PRO_MESSAGE = "CAS 自动生成与定时跨盘补漏属于 Pro 进阶能力，请在『设置 → 授权与版本』激活授权后使用"


class StrmBackfillNfoIn(BaseModel):
    dir_prefix: str | None = Field(default=None, max_length=500)
    mode: str = Field(default="missing_only", pattern="^(missing_only|overwrite)$")
    download_images: bool = True
    download_episode_thumbs: bool = False
    async_mode: bool = False
    concurrency: int = Field(default=3, ge=1, le=6)
    tmdb_qps: float = Field(default=5.0, ge=0.5, le=12.0)


@router.post("/strm/backfill-nfo", dependencies=[Depends(require_permissions_scoped(TASK_WRITE))])
def post_dl302_strm_backfill_nfo(
    request: Request,
    payload: StrmBackfillNfoIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user_scoped),
    db: Session = Depends(get_db),
):
    """R2-90 / v2.52.0: 扫描本地 STRM 库并补齐缺失的 movie.nfo / tvshow.nfo / poster.jpg / fanart.jpg（支持异步后台进度与限速并发）。"""
    from app.services.media_post.nfo import backfill_strm_nfo_and_artwork
    from app.services.strm_scrape import scraper

    body = payload or StrmBackfillNfoIn()
    if body.async_mode:
        res = scraper.submit_scrape_job(
            dir_prefix=body.dir_prefix,
            mode=body.mode,
            download_images=body.download_images,
            download_episode_thumbs=body.download_episode_thumbs,
            auto_refresh_index=True,
            concurrency=body.concurrency,
            tmdb_qps=body.tmdb_qps,
        )
    else:
        res = backfill_strm_nfo_and_artwork(
            db,
            dir_prefix=body.dir_prefix,
            mode=body.mode,
            download_images=body.download_images,
            download_episode_thumbs=body.download_episode_thumbs,
            concurrency=body.concurrency,
            tmdb_qps=body.tmdb_qps,
        )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="dl302.strm.backfill_nfo",
        target_type="strm",
        target_id=body.dir_prefix or "all",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok", True)),
    )
    db.commit()
    return res


@router.get("/cas/automation", dependencies=[Depends(require_permissions_scoped(TASK_READ))])
def get_dl302_cas_automation(db: Session = Depends(get_db)) -> dict[str, object]:
    """v2.45.0: 查询 CAS 自动化配置与防抖队列/最近运行状态。"""
    from app.services.cas_automation import get_cas_automation_status

    return get_cas_automation_status(db)


@router.put("/cas/automation", dependencies=[Depends(require_permissions_scoped(TASK_WRITE))])
def put_dl302_cas_automation(
    request: Request,
    payload: CasAutomationConfigIn,
    current: CurrentUser = Depends(get_current_user_scoped),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """v2.45.0: 更新 CAS 自动化配置并热重载夜间低峰定时补漏任务。"""
    from app.services.cas_automation import get_cas_automation_status, save_cas_automation_config

    pro_engine_bridge.require_pro(_CAS_AUTO_PRO_MESSAGE)
    save_cas_automation_config(db, payload.model_dump())
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="dl302.cas.automation.update",
        target_type="cas_automation",
        target_id="global",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return get_cas_automation_status(db)


@router.post("/cas/automation/run", dependencies=[Depends(require_permissions_scoped(TASK_WRITE))])
def post_dl302_cas_automation_run(
    request: Request,
    payload: CasAutomationRunIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user_scoped),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """v2.45.0: 手动立即执行一次 CAS 自动化增量补漏。"""
    from app.services.cas_automation import run_cas_auto_reconcile

    pro_engine_bridge.require_pro(_CAS_AUTO_PRO_MESSAGE)
    body = payload or CasAutomationRunIn()
    res = run_cas_auto_reconcile(
        trigger="manual",
        force_ignore_quiet=bool(body.force_ignore_quiet),
        account_id=body.account_id,
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="dl302.cas.automation.run",
        target_type="cas_automation",
        target_id=str(body.account_id or "all"),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok", True)),
    )
    db.commit()
    return res


class StaticLibraryProbeConfigIn(BaseModel):
    enabled: bool = False
    interval_minutes: int = Field(default=360, ge=30, le=10080)
    max_top_dirs_per_account: int = Field(default=30, ge=1, le=200)
    account_ids: list[int] = Field(default_factory=list)
    trigger_strm_sync: bool = True


class StaticLibraryProbeRunIn(BaseModel):
    account_ids: list[int] | None = None
    dry_run: bool = False


@router.get("/static-probe", dependencies=[Depends(require_permissions_scoped(TASK_READ))])
def get_dl302_static_probe(db: Session = Depends(get_db)) -> dict[str, object]:
    """v2.45.7: 查询静态大库父目录 mtime 低频轻探针配置与运行状态。"""
    from app.services.static_library_probe import get_static_library_probe_status

    return get_static_library_probe_status(db)


@router.put("/static-probe", dependencies=[Depends(require_permissions_scoped(TASK_WRITE))])
def put_dl302_static_probe(
    request: Request,
    payload: StaticLibraryProbeConfigIn,
    current: CurrentUser = Depends(get_current_user_scoped),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """v2.45.7: 更新静态大库父目录 mtime 轻探针配置并热重载定时任务。"""
    from app.services.static_library_probe import get_static_library_probe_status, save_static_library_probe_config

    save_static_library_probe_config(db, payload.model_dump())
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="dl302.static_probe.update",
        target_type="static_library_probe",
        target_id="global",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return get_static_library_probe_status(db)


@router.post("/static-probe/run", dependencies=[Depends(require_permissions_scoped(TASK_WRITE))])
def post_dl302_static_probe_run(
    request: Request,
    payload: StaticLibraryProbeRunIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user_scoped),
) -> dict[str, object]:
    """v2.45.7: 手动触发一轮静态大库父目录 mtime 轻探针（网盘 I/O 期间不持 DB 长连接）。"""
    from app.services.static_library_probe import run_static_library_mtime_probe, write_probe_run_audit

    body = payload or StaticLibraryProbeRunIn()
    res = run_static_library_mtime_probe(
        None,
        trigger="manual",
        account_ids=body.account_ids,
        dry_run=bool(body.dry_run),
    )
    write_probe_run_audit(
        actor_user_id=current.user.id,
        target_id=",".join(str(x) for x in (body.account_ids or [])) or "all",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok", True)),
    )
    return res


class DL302SidecarMirrorRunIn(BaseModel):
    full_library: Literal[True] = True
    account_id: int | None = None
    dry_run: bool = False
    max_files: int = Field(default=200, ge=1, le=2000)
    sync: bool = False
    categories: list[str] | None = None
    overwrite_existing: bool = False


@router.get("/strm/mirror-sidecars/status", dependencies=[Depends(require_permissions_scoped(TASK_READ))])
def get_dl302_strm_mirror_sidecars_status() -> dict[str, object]:
    """v2.52.1: 查询伴随元数据镜像后台实时进度（含百分比/ETA/当前文件）与最近执行结果。"""
    from app.services.dl302_strm_parts.sidecar_mirror import get_sidecar_mirror_status

    return get_sidecar_mirror_status()


@router.post("/strm/mirror-sidecars/stop", dependencies=[Depends(require_permissions_scoped(TASK_WRITE))])
def post_dl302_strm_mirror_sidecars_stop() -> dict[str, object]:
    """v2.52.1: 协作式安全停止后台正在执行的伴随元数据镜像任务。"""
    from app.services.dl302_strm_parts.sidecar_mirror import stop_sidecar_mirror

    return stop_sidecar_mirror()


@router.post("/strm/mirror-sidecars", dependencies=[Depends(require_permissions_scoped(TASK_WRITE))])
def post_dl302_strm_mirror_sidecars(
    request: Request,
    payload: DL302SidecarMirrorRunIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user_scoped),
) -> dict[str, object]:
    """v2.52.1: 触发 STRM 伴随元数据镜像（支持类型筛选与本地非空文件保护；实拉默认后台直连限速异步）。"""
    from app.services.post_ingest_pipeline import run_manual_sidecar_mirror

    body = payload or DL302SidecarMirrorRunIn()
    return run_manual_sidecar_mirror(
        account_id=body.account_id,
        dry_run=bool(body.dry_run),
        max_files=int(body.max_files or 200),
        sync=bool(body.sync),
        categories=body.categories,
        overwrite_existing=bool(body.overwrite_existing),
        actor_user_id=current.user.id,
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )


class DL302StrmDeleteSyncQuickEnableIn(BaseModel):
    enable_115_realtime: bool = True
    enable_115_delete_sync: bool = True
    interval_seconds: int = Field(default=30, ge=15, le=120)
    enable_auto_refresh_media: bool = True
    account_ids: list[int] | None = None


@router.get("/strm/delete-sync/status", dependencies=[Depends(require_permissions_scoped(TASK_READ))])
def get_dl302_strm_delete_sync_status(db: Session = Depends(get_db)) -> dict[str, object]:
    """v2.55.0: 查询全栈「删源即时联动」就绪态（站内 0 秒直推 + 115 实时守护 + Emby/Jellyfin 局部刷新）。"""
    from app.services.dl302_strm_parts.delete_sync import get_strm_delete_sync_status

    return get_strm_delete_sync_status(db)


@router.post(
    "/strm/delete-sync/quick-enable",
    dependencies=[Depends(require_permissions_scoped(TASK_WRITE, DRIVE_ACCOUNT_WRITE))],
)
def post_dl302_strm_delete_sync_quick_enable(
    request: Request,
    payload: DL302StrmDeleteSyncQuickEnableIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user_scoped),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """v2.55.0: 一键开启/配置「删源即时联动」（115 实时守护 + 删除同步清理 STRM/空作品目录 + Emby 局部刷新）。"""
    from app.services.dl302_strm_parts.delete_sync import quick_enable_strm_delete_sync
    from app.services.lsdir_engine.life_115_daemon import life_115_realtime_daemon

    body = payload or DL302StrmDeleteSyncQuickEnableIn()
    res = quick_enable_strm_delete_sync(
        db,
        enable_115_realtime=bool(body.enable_115_realtime),
        enable_115_delete_sync=bool(body.enable_115_delete_sync),
        interval_seconds=int(body.interval_seconds or 30),
        enable_auto_refresh_media=bool(body.enable_auto_refresh_media),
        account_ids=body.account_ids,
        defer_wake=True,
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="dl302.strm.delete_sync.quick_enable",
        target_type="dl302_setting",
        target_id="global",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok")),
        detail=str(res.get("message") or "")[:200],
    )
    db.commit()
    try:
        life_115_realtime_daemon.notify_config_changed()
    except Exception as wake_exc:
        logger.debug("wake 115 realtime daemon after route commit skipped: %s", wake_exc)
    return res


class GhostCleanupIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dry_run: StrictBool = True
    entry_keys: list[str] | None = None


class GhostDismissIn(BaseModel):
    entry_keys: list[str]


@router.get("/strm/ghost-deadlinks", dependencies=[Depends(require_permissions_scoped(TASK_READ))])
def get_ghost_deadlinks(include_observing: bool = False) -> dict[str, object]:
    from app.services.dl302_strm_parts.ghost_deadlink_ledger import list_ghost_deadlinks

    return list_ghost_deadlinks(include_observing=include_observing)


@router.post("/strm/ghost-deadlinks/cleanup", dependencies=[Depends(require_permissions_scoped(TASK_WRITE))])
def post_ghost_cleanup(payload: GhostCleanupIn) -> dict[str, object]:
    from app.services.dl302_strm_parts.ghost_deadlink_ledger import cleanup_ghost_deadlinks

    return cleanup_ghost_deadlinks(dry_run=payload.dry_run, entry_keys=payload.entry_keys)


@router.post("/strm/ghost-deadlinks/dismiss", dependencies=[Depends(require_permissions_scoped(TASK_WRITE))])
def post_ghost_dismiss(payload: GhostDismissIn) -> dict[str, int]:
    from app.services.dl302_strm_parts.ghost_deadlink_ledger import dismiss_ghost_deadlinks

    return dismiss_ghost_deadlinks(entry_keys=payload.entry_keys)
