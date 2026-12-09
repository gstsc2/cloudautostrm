"""v2.61.0 Batch A3: Shell 侧开放驱动代理内部路由（挂载至 `/api/internal/drive-provider/v1`）。

安全与架构约束：
- 全部端点强制 `include_in_schema=False`，且首行执行 `verify_internal_loopback_request(request)`；
- 由 Nginx `location ^~ /api/internal/ { return 404; }` 彻底阻断外网访问；
- 严禁在路由层出现裸 `ThreadPoolExecutor` / `SessionLocal`（统一委派至 `drive_provider_service`）。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from app.core.internal_token import verify_internal_loopback_request
from app.db.session import get_db
from app.services.drive_provider_service import (
    provider_download_by_fid,
    provider_ensure_dir,
    provider_list_dir,
    provider_resolve_by_path,
    run_in_drive_provider_pool,
)

router = APIRouter()


class DriveProviderDownloadByFidIn(BaseModel):
    account_id: int = Field(ge=1)
    fid: str = Field(min_length=1, max_length=256)
    mode: str = Field(default="info", max_length=32)
    user_agent: str = Field(default="", max_length=512)
    file_size: int = Field(default=0, ge=0)
    pickcode: str = Field(default="", max_length=256)
    download_api: str = Field(default="", max_length=64)
    quality: str = Field(default="", max_length=64)
    allow_raw_fallback: bool = True
    priority: int | str = Field(default="playback")


class DriveProviderResolveByPathIn(BaseModel):
    account_id: int = Field(ge=1)
    path: str = Field(min_length=1, max_length=2048)
    user_agent: str = Field(default="", max_length=512)
    download_api: str = Field(default="", max_length=64)
    quality: str = Field(default="", max_length=64)
    allow_raw_fallback: bool = True
    priority: int | str = Field(default="playback")


class DriveProviderEnsureDirIn(BaseModel):
    account_id: int = Field(ge=1)
    dir_path: str = Field(min_length=1, max_length=2048)
    create_if_missing: bool = True


class DriveProviderListDirIn(BaseModel):
    account_id: int = Field(ge=1)
    path: str = Field(default="/", max_length=2048)
    fid: str = Field(default="", max_length=256)


def _get_db_override_fn(request: Request) -> Any:
    overrides = getattr(getattr(request, "app", None), "dependency_overrides", None) or {}
    override_fn = overrides.get(get_db)
    return override_fn if callable(override_fn) else None


@router.post("/download-by-fid", include_in_schema=False)
async def post_drive_provider_download_by_fid(
    payload: DriveProviderDownloadByFidIn,
    request: Request,
) -> dict[str, Any]:
    """经 Shell 专用驱动线程池按 fid 解析网盘下载直链。"""
    verify_internal_loopback_request(request)
    return await run_in_drive_provider_pool(
        provider_download_by_fid,
        payload.account_id,
        payload.fid,
        mode=payload.mode,
        user_agent=payload.user_agent,
        file_size=payload.file_size,
        pickcode=payload.pickcode,
        download_api=payload.download_api,
        quality=payload.quality,
        allow_raw_fallback=payload.allow_raw_fallback,
        priority=payload.priority,
        db_override_fn=_get_db_override_fn(request),
    )


@router.post("/resolve-by-path", include_in_schema=False)
async def post_drive_provider_resolve_by_path(
    payload: DriveProviderResolveByPathIn,
    request: Request,
) -> dict[str, Any]:
    """经 Shell 专用驱动线程池按路径解析网盘下载直链。"""
    verify_internal_loopback_request(request)
    return await run_in_drive_provider_pool(
        provider_resolve_by_path,
        payload.account_id,
        payload.path,
        user_agent=payload.user_agent,
        download_api=payload.download_api,
        quality=payload.quality,
        allow_raw_fallback=payload.allow_raw_fallback,
        priority=payload.priority,
        db_override_fn=_get_db_override_fn(request),
    )


@router.post("/ensure-dir", include_in_schema=False)
async def post_drive_provider_ensure_dir(
    payload: DriveProviderEnsureDirIn,
    request: Request,
) -> dict[str, Any]:
    """经 Shell 专用驱动线程池定位或创建云盘目录。"""
    verify_internal_loopback_request(request)
    return await run_in_drive_provider_pool(
        provider_ensure_dir,
        payload.account_id,
        payload.dir_path,
        create_if_missing=payload.create_if_missing,
        db_override_fn=_get_db_override_fn(request),
    )


@router.post("/list-dir", include_in_schema=False)
async def post_drive_provider_list_dir(
    payload: DriveProviderListDirIn,
    request: Request,
) -> dict[str, Any]:
    """经 Shell 专用驱动线程池列举云盘目录。"""
    verify_internal_loopback_request(request)
    return await run_in_drive_provider_pool(
        provider_list_dir,
        payload.account_id,
        payload.path,
        fid=payload.fid,
        db_override_fn=_get_db_override_fn(request),
    )
