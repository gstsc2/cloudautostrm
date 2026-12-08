"""v2.56.0: 网盘媒体库治理 REST API（挂载于 `/api/library-governance`）。

- B-1: 网盘媒体库重复文件精准去重（精确哈希+同体积 / 同作品同体积 + 回收站软删 + 0 秒同步清理 .strm 与空目录 + Emby 局部刷新）
- B-2: 蓝光原盘（BDMV 文件夹 / .iso 镜像）自动识别与一键迁移至蓝光原盘目录（整目录原子移动 + 缓存/STRM 同步更新）
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Body, Depends, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.errors import not_found
from app.core.net_safety import get_client_ip
from app.core.permissions import TASK_READ, TASK_WRITE
from app.db.session import get_db
from app.services import audit, bluray_migrate, library_dedup

router = APIRouter()


# ---------------- B-1: 网盘媒体库重复去重 ----------------


class DedupScanIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_id: int | None = Field(default=None, ge=1)
    root_path: str | None = Field(default="/", max_length=512)
    mode: Literal["exact_hash", "same_work_same_size", "both"] = "exact_hash"
    min_size_mb: int = Field(default=50, ge=1, le=102400)
    keep_strategy: Literal["canonical_path", "oldest", "newest"] = "canonical_path"
    limit_groups: int = Field(default=200, ge=1, le=1000)


class DedupExecuteGroupIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_id: int = Field(ge=1)
    keep_id: int = Field(ge=1)
    delete_ids: list[int] = Field(min_length=1, max_length=50)


class DedupExecuteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    groups: list[DedupExecuteGroupIn] = Field(min_length=1, max_length=500)
    sync_strm: bool = True


@router.post("/dedup/scan", dependencies=[Depends(require_permissions(TASK_READ))])
def post_dedup_scan(
    payload: DedupScanIn | None = Body(default=None),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """只读零云盘 API 扫描网盘重复媒体文件组（默认精确哈希+同体积零误杀）。"""
    _ = current
    body = payload or DedupScanIn()
    return library_dedup.scan_duplicate_cloud_media(
        db,
        account_id=body.account_id,
        root_path=body.root_path,
        mode=body.mode,
        min_size_mb=body.min_size_mb,
        keep_strategy=body.keep_strategy,
        limit_groups=body.limit_groups,
    )


@router.post("/dedup/execute", status_code=202, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_dedup_execute(
    request: Request,
    payload: DedupExecuteIn,
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """提交后台网盘重复去重任务（软删移入回收站 + 0 秒清理 .strm/空目录 + 局部刷新媒体库）。"""
    res = library_dedup.submit_dedup_job(
        db,
        groups=[g.model_dump() for g in payload.groups],
        sync_strm=bool(payload.sync_strm),
        deleted_by=str(current.user.username or ""),
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="library_dedup.execute",
        target_type="library_dedup",
        target_id=str(res.get("job_id") or ""),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
        detail=f"groups={len(payload.groups)} sync_strm={payload.sync_strm}",
    )
    db.commit()
    return res


@router.get("/dedup/jobs/{job_id}", dependencies=[Depends(require_permissions(TASK_READ))])
def get_dedup_job(
    job_id: str,
    current: CurrentUser = Depends(get_current_user),
):
    """查询网盘重复去重后台任务进度（传 latest 获取最近任务）。"""
    _ = current
    job = library_dedup.get_dedup_job(job_id)
    if job is None:
        if job_id == "latest":
            return {"ok": True, "job": None}
        raise not_found("LIBRARY_DEDUP_JOB_NOT_FOUND", f"去重任务 {job_id} 不存在或已过期")
    return {"ok": True, "job": job}


@router.post("/dedup/jobs/{job_id}/pause", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_dedup_job_pause(
    request: Request,
    job_id: str,
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """安全暂停正在运行的网盘重复去重任务。"""
    job = library_dedup.pause_dedup_job(job_id)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="library_dedup.pause",
        target_type="library_dedup",
        target_id=str(job_id),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
        detail="pause_requested=True",
    )
    db.commit()
    return {"ok": True, "job": job, "message": "已发送安全暂停信号"}


# ---------------- B-2: 蓝光原盘（BDMV / .iso）识别与迁移 ----------------


class BlurayScanIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_id: int | None = Field(default=None, ge=1)
    source_root: str | None = Field(default="/", max_length=512)
    target_dir: str = Field(default="/媒体库/蓝光原盘", min_length=2, max_length=512)
    include_bdmv: bool = True
    include_iso: bool = True
    include_remux_video: bool = True
    min_iso_size_mb: int = Field(default=1024, ge=50, le=102400)
    min_video_size_gb: int = Field(default=20, ge=1, le=500)
    video_keywords: str = Field(
        default="Remux,BDRemux,BluRay,Blu-Ray,UHD,蓝光原盘,4K原盘,原盘",
        max_length=300,
    )
    move_matching_sidecars: bool = True
    limit: int = Field(default=300, ge=1, le=1000)


class BlurayExecuteItemIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_id: int = Field(ge=1)
    source_path: str = Field(min_length=2, max_length=1024)
    source_fid: str = Field(default="", max_length=128)
    move_unit: Literal["dir", "file"] = "dir"
    dest_parent_dir: str | None = Field(default=None, max_length=1024)
    size_bytes: int = Field(default=0, ge=0)


class BlurayExecuteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_dir: str = Field(min_length=2, max_length=512)
    items: list[BlurayExecuteItemIn] = Field(min_length=1, max_length=300)
    conflict_policy: Literal["skip"] = "skip"
    sync_strm: bool = True
    move_matching_sidecars: bool = True


@router.post("/bluray/scan", dependencies=[Depends(require_permissions(TASK_READ))])
def post_bluray_scan(
    payload: BlurayScanIn | None = Body(default=None),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """只读零云盘 API 扫描混在普通电影目录中的蓝光原盘（BDMV 文件夹 / .iso 镜像 / 封装版 4K 蓝光原盘电影 .mkv/.mp4）。"""
    _ = current
    body = payload or BlurayScanIn()
    return bluray_migrate.scan_bluray_discs(
        db,
        account_id=body.account_id,
        source_root=body.source_root,
        target_dir=body.target_dir,
        include_bdmv=body.include_bdmv,
        include_iso=body.include_iso,
        include_remux_video=body.include_remux_video,
        min_iso_size_mb=body.min_iso_size_mb,
        min_video_size_gb=body.min_video_size_gb,
        video_keywords=body.video_keywords,
        move_matching_sidecars=body.move_matching_sidecars,
        limit=body.limit,
    )


@router.post("/bluray/execute", status_code=202, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_bluray_execute(
    request: Request,
    payload: BlurayExecuteIn,
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """提交后台蓝光原盘一键归集任务（原子移动 + 可选同名外挂字幕联动 + 缓存迁移 + STRM 同步 + Emby 局部刷新）。"""
    res = bluray_migrate.submit_bluray_migrate_job(
        db,
        target_dir=payload.target_dir,
        items=[it.model_dump() for it in payload.items],
        conflict_policy=payload.conflict_policy,
        sync_strm=bool(payload.sync_strm),
        move_matching_sidecars=bool(payload.move_matching_sidecars),
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="bluray_migrate.execute",
        target_type="bluray_migrate",
        target_id=str(res.get("job_id") or ""),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
        detail=f"target_dir={payload.target_dir} items={len(payload.items)} sync_strm={payload.sync_strm}",
    )
    db.commit()
    return res


@router.get("/bluray/jobs/{job_id}", dependencies=[Depends(require_permissions(TASK_READ))])
def get_bluray_job(
    job_id: str,
    current: CurrentUser = Depends(get_current_user),
):
    """查询蓝光原盘归集后台任务进度（传 latest 获取最近任务）。"""
    _ = current
    job = bluray_migrate.get_bluray_job(job_id)
    if job is None:
        if job_id == "latest":
            return {"ok": True, "job": None}
        raise not_found("BLURAY_MIGRATE_JOB_NOT_FOUND", f"蓝光原盘归集任务 {job_id} 不存在或已过期")
    return {"ok": True, "job": job}


@router.post("/bluray/jobs/{job_id}/pause", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_bluray_job_pause(
    request: Request,
    job_id: str,
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """安全暂停正在运行的蓝光原盘归集任务。"""
    job = bluray_migrate.pause_bluray_job(job_id)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="bluray_migrate.pause",
        target_type="bluray_migrate",
        target_id=str(job_id),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
        detail="pause_requested=True",
    )
    db.commit()
    return {"ok": True, "job": job, "message": "已发送安全暂停信号"}
