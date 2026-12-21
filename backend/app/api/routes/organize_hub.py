"""v2.39.12: 整理中心统一 API（整理记录总账 + 三档防复活删除 + 全站手动整理 + 统一文件管理）。

路由统一挂在 `/api/organize-hub` 下：
- 读：TASK_READ
- 写（删除/整理/建目录/重命名/清幽灵缓存）：TASK_WRITE
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field, StrictBool
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user_scoped, require_permissions, require_permissions_scoped
from app.core.net_safety import get_client_ip
from app.core.permissions import TASK_READ, TASK_WRITE
from app.db.session import get_db
from app.services import audit, file_manager, manual_organize_ops, organize_hub_short_session, organize_records

router = APIRouter()


def _actor_username(user: CurrentUser) -> str:
    inner = getattr(user, "user", None)
    return str(getattr(inner, "username", "") or "")


def _actor_user_id(user: CurrentUser) -> int | None:
    inner = getattr(user, "user", None)
    uid = getattr(inner, "id", None)
    return int(uid) if uid is not None else None


class RecordDeletePreviewIn(BaseModel):
    record_ids: list[str] = Field(default_factory=list)
    mode: Literal["record_only", "record_and_media", "thorough"] = "record_only"


class RecordDeleteExecuteIn(BaseModel):
    preview_token: str = ""
    truncated: bool = False
    record_ids: list[str] = Field(default_factory=list)
    mode: Literal["record_only", "record_and_media", "thorough"] = "record_only"
    pause_related_tasks: bool = True
    allow_permanent_delete: bool = False


class RecordIgnoreIn(BaseModel):
    record_ids: list[str] = Field(default_factory=list)


class ManualOrganizeItemIn(BaseModel):
    path: str = ""
    origin_path: str = ""
    name: str = ""
    origin_name: str = ""
    fid: str = ""
    record_id: str = ""
    is_dir: bool = False
    size: int = 0


class ManualOrganizeItemOverrideIn(BaseModel):
    origin_path: str
    confirm: bool = True
    season: int | None = Field(default=None, ge=0, le=99)
    episode: int | None = Field(default=None, ge=1, le=9999)


class ManualOrganizeIn(BaseModel):
    storage_kind: Literal["cloud", "local"] = "cloud"
    account_id: int | None = None
    account_name: str = ""
    action: Literal["auto", "move", "rename", "hardlink", "symlink", "copy"] = "auto"
    target_root: str = ""
    media_type: str = ""
    title: str = ""
    year: int | None = None
    season: int | None = None
    episode: int | None = None
    episode_offset: str = ""
    part: str = ""
    version_tag: str = ""
    tmdb_id: int | None = None
    category: str = ""
    naming_preset: Literal["global", "standard", "multi_version", "magic_regex", "custom"] = "global"
    custom_tv_template: str = ""
    custom_movie_template: str = ""
    magic_regex_key: str = ""
    variety_mode: Literal["global", "date_seq", "slot", "tmdb_season", "keep_name"] = "global"
    variety_extra_policy: Literal["", "same_season", "season00", "exclude"] = ""
    exclude_keywords: list[str] | str = ""
    tmdb_season_skip_unmatched: StrictBool = False
    classify_by_type: bool = False
    classify_by_category: bool = False
    min_file_size_mb: float = Field(default=0.0, ge=0.0, le=102400.0)
    sync_strm: bool = True
    scrape_nfo: bool = True
    save_as_identify_word: bool = False
    identify_word_pattern: str = ""
    async_mode: bool = False
    items: list[ManualOrganizeItemIn] = Field(default_factory=list)
    item_overrides: list[ManualOrganizeItemOverrideIn] = Field(default_factory=list)


class ManualScrapeIn(BaseModel):
    storage_kind: Literal["cloud", "local"] = "cloud"
    account_id: int | None = None
    account_name: str = ""
    paths: list[str] = Field(default_factory=list)
    is_dirs: list[bool] | None = None
    media_type: Literal["auto", "movie", "tv"] = "auto"
    tmdb_id: int | None = None
    title: str = ""
    year: int | None = None
    overwrite: bool = True
    download_images: bool = True


class FileMkdirIn(BaseModel):
    source_key: str
    parent_path: str = ""
    name: str


class FileRenameIn(BaseModel):
    source_key: str
    path: str
    fid: str = ""
    new_name: str


class FileEvictGhostIn(BaseModel):
    source_key: str
    path: str


class FileDeleteItemIn(BaseModel):
    path: str
    size: int | None = None
    updated_at: str | None = None
    name: str = ""
    fid: str = ""
    is_dir: bool = False


class FileDeletePreviewIn(BaseModel):
    source_key: str
    items: list[FileDeleteItemIn] = Field(default_factory=list)
    mode: Literal["record_only", "record_and_media", "thorough"] = "record_and_media"


class FileDeleteExecuteIn(BaseModel):
    preview_token: str = ""
    truncated: bool = False
    source_key: str
    items: list[FileDeleteItemIn] = Field(default_factory=list)
    mode: Literal["record_only", "record_and_media", "thorough"] = "record_and_media"
    pause_related_tasks: bool = True
    allow_permanent_delete: bool = False


# ---------------------------------------------------------------------------
# 1. 整理记录总账 + 三档防复活删除
# ---------------------------------------------------------------------------
@router.get("/records")
def api_list_organize_records(
    q: str = Query(default="", max_length=200),
    storage: Literal["all", "cloud", "local"] = Query(default="all"),
    account_name: str = Query(default="", max_length=120),
    source: Literal["all", "drama", "monitor"] = Query(default="all"),
    status: Literal["all", "success", "needs_confirm", "failed", "skipped", "today"] = Query(default="all"),
    identify_source: Literal["all", "ai", "ai_hit", "ai_miss", "tmdb", "rule", "manual"] = Query(default="all"),
    group_by: Literal["item", "work"] = Query(default="item"),
    page: int = Query(default=1, ge=1, le=500),
    page_size: int = Query(default=30, ge=1, le=200),
    db: Session = Depends(get_db),
    _: CurrentUser = Depends(require_permissions(TASK_READ)),
) -> dict[str, Any]:
    return organize_records.list_organize_records(
        db,
        q=q,
        storage=storage,
        account_name=account_name,
        source=source,
        status=status,
        identify_source=identify_source,
        group_by=group_by,
        page=page,
        page_size=page_size,
    )


@router.get("/records/work-items")
def api_list_work_record_items(
    work_key: str = Query(..., min_length=3, max_length=300),
    limit: int = Query(default=500, ge=1, le=500),
    db: Session = Depends(get_db),
    _: CurrentUser = Depends(require_permissions(TASK_READ)),
) -> dict[str, Any]:
    """v3.3.1 (INV-52): 拉取单部作品全部整理记录明细（供整部重整不截断于 8 条）。"""
    return organize_records.list_work_record_items(db, work_key=work_key, limit=limit)


@router.post("/records/delete-preview")
def api_preview_record_delete(
    body: RecordDeletePreviewIn,
    db: Session = Depends(get_db),
    _: CurrentUser = Depends(require_permissions(TASK_READ)),
) -> dict[str, Any]:
    return organize_records.preview_thorough_delete(
        db,
        record_ids=body.record_ids,
        mode=body.mode,
    )


@router.post("/records/delete")
def api_execute_record_delete(
    request: Request,
    body: RecordDeleteExecuteIn,
    user: CurrentUser = Depends(get_current_user_scoped),
    _: None = Depends(require_permissions_scoped(TASK_WRITE)),
) -> dict[str, Any]:
    return organize_hub_short_session.execute_thorough_delete_short_session(
        preview_token=body.preview_token if not body.truncated else "",
        record_ids=body.record_ids,
        mode=body.mode,
        pause_related_tasks=body.pause_related_tasks,
        allow_permanent_delete=body.allow_permanent_delete,
        actor_username=_actor_username(user),
        actor_user_id=_actor_user_id(user),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )


@router.post("/records/ignore")
def api_ignore_organize_records(
    request: Request,
    body: RecordIgnoreIn,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(require_permissions(TASK_WRITE)),
) -> dict[str, Any]:
    """温和消除失败/待确认红点（仅更新记录状态，绝不触碰网盘文件或 STRM）。"""
    res = organize_records.ignore_organize_records(db, record_ids=body.record_ids)
    audit.write_audit_log(
        db,
        actor_user_id=_actor_user_id(user),
        action="organize_hub.records.ignore",
        target_type="organize_records",
        target_id=f"count:{int(res.get('ignored') or 0)}",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return res


@router.get("/library-index")
def api_get_library_status_index(
    db: Session = Depends(get_db),
    _: CurrentUser = Depends(require_permissions(TASK_READ)),
) -> dict[str, Any]:
    """v2.39.13: 返回已入库 & 追更中 TMDB 索引，供发现页展示绿色已入库对勾与隐藏已入库过滤。"""
    return organize_records.build_library_status_index(db)


# ---------------------------------------------------------------------------
# 2. 全站统一「手动整理」抽屉引擎（配置项 + 预览 + 同步/异步执行 + 批次历史/回滚 + 一键刮削）
# ---------------------------------------------------------------------------
@router.get("/manual-organize/options")
def api_get_manual_organize_options(
    db: Session = Depends(get_db),
    _: CurrentUser = Depends(require_permissions(TASK_READ)),
) -> dict[str, Any]:
    return manual_organize_ops.get_manual_organize_options(db)


@router.post("/manual-organize/preview")
def api_preview_manual_organize(
    body: ManualOrganizeIn,
    db: Session = Depends(get_db),
    _: CurrentUser = Depends(require_permissions(TASK_READ)),
) -> dict[str, Any]:
    return organize_records.preview_manual_organize(db, body.model_dump())


@router.post("/manual-organize/apply")
def api_apply_manual_organize(
    request: Request,
    body: ManualOrganizeIn,
    user: CurrentUser = Depends(get_current_user_scoped),
    _: None = Depends(require_permissions_scoped(TASK_WRITE)),
) -> dict[str, Any]:
    return organize_hub_short_session.apply_manual_organize_short_session(
        payload=body.model_dump(),
        async_mode=body.async_mode,
        storage_kind=body.storage_kind,
        target_id=str(body.account_id or body.account_name or "local"),
        actor_username=_actor_username(user),
        actor_user_id=_actor_user_id(user),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )


@router.get("/manual-organize/state")
def api_get_manual_organize_state(
    _: CurrentUser = Depends(require_permissions(TASK_READ)),
) -> dict[str, Any]:
    return manual_organize_ops.get_manual_organize_state()


@router.get("/manual-organize/jobs/{job_id}")
def api_get_manual_organize_job(
    job_id: str,
    _: CurrentUser = Depends(require_permissions(TASK_READ)),
) -> dict[str, Any]:
    return manual_organize_ops.get_manual_organize_job(job_id)


@router.post("/manual-organize/jobs/{job_id}/cancel")
def api_cancel_manual_organize_job(
    request: Request,
    job_id: str,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(require_permissions(TASK_WRITE)),
) -> dict[str, Any]:
    res = manual_organize_ops.cancel_manual_organize_job(job_id)
    audit.write_audit_log(
        db,
        actor_user_id=_actor_user_id(user),
        action="organize_hub.manual_organize.cancel",
        target_type="manual_organize_job",
        target_id=job_id[:120],
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return res


@router.get("/manual-organize/batches")
def api_list_organize_batches(
    limit: int = Query(default=30, ge=1, le=100),
    db: Session = Depends(get_db),
    _: CurrentUser = Depends(require_permissions(TASK_READ)),
) -> dict[str, Any]:
    return manual_organize_ops.list_organize_batches(db, limit=limit)


@router.post("/manual-organize/batches/{batch_id}/rollback")
def api_rollback_organize_batch(
    request: Request,
    batch_id: int,
    user: CurrentUser = Depends(get_current_user_scoped),
    _: None = Depends(require_permissions_scoped(TASK_WRITE)),
) -> dict[str, Any]:
    return organize_hub_short_session.rollback_organize_batch_short_session(
        batch_id=batch_id,
        actor_username=_actor_username(user),
        actor_user_id=_actor_user_id(user),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )


@router.post("/manual-scrape")
def api_run_manual_scrape(
    request: Request,
    body: ManualScrapeIn,
    user: CurrentUser = Depends(get_current_user_scoped),
    _: None = Depends(require_permissions_scoped(TASK_WRITE)),
) -> dict[str, Any]:
    return organize_hub_short_session.run_manual_scrape_short_session(
        body_kwargs={
            "storage_kind": body.storage_kind,
            "account_id": body.account_id,
            "account_name": body.account_name,
            "paths": body.paths,
            "is_dirs": body.is_dirs,
            "media_type": body.media_type,
            "tmdb_id": body.tmdb_id,
            "title": body.title,
            "year": body.year,
            "overwrite": body.overwrite,
            "download_images": body.download_images,
        },
        storage_kind=body.storage_kind,
        target_id=f"{body.account_id or body.account_name or 'local'}:{len(body.paths)}",
        actor_user_id=_actor_user_id(user),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )


# ---------------------------------------------------------------------------
# 3. 统一「文件管理」中心（8 大网盘 + 授权本地目录 + 零风控搜索 + 防幽灵缓存）
# ---------------------------------------------------------------------------
@router.get("/files/sources")
def api_list_storage_sources(
    db: Session = Depends(get_db),
    _: CurrentUser = Depends(require_permissions(TASK_READ)),
) -> dict[str, Any]:
    return file_manager.list_storage_sources(db)


@router.get("/files/browse")
def api_browse_storage_dir(
    source_key: str = Query(..., min_length=2, max_length=120),
    path: str = Query(default="", max_length=1000),
    refresh: bool = Query(default=False),
    intent: str = Query(default="browse", pattern="^(browse|dir_picker|pre_write)$"),
    _: None = Depends(require_permissions_scoped(TASK_READ)),
) -> dict[str, Any]:
    return file_manager.browse_storage_dir_short_session(
        source_key=source_key,
        path=path,
        refresh=refresh,
        intent=intent,
    )


@router.get("/files/search")
def api_search_storage_files(
    source_key: str = Query(..., min_length=2, max_length=120),
    path: str = Query(default="", max_length=1000),
    q: str = Query(default="", max_length=200),
    case_sensitive: bool = Query(default=False),
    cloud_live: bool = Query(default=False),
    _: None = Depends(require_permissions_scoped(TASK_READ)),
) -> dict[str, Any]:
    return organize_hub_short_session.search_storage_files_short_session(
        source_key=source_key,
        path=path,
        q=q,
        case_sensitive=case_sensitive,
        cloud_live=cloud_live,
    )


@router.post("/files/mkdir")
def api_mkdir_in_storage(
    request: Request,
    body: FileMkdirIn,
    user: CurrentUser = Depends(get_current_user_scoped),
    _: None = Depends(require_permissions_scoped(TASK_WRITE)),
) -> dict[str, Any]:
    return organize_hub_short_session.mkdir_in_storage_short_session(
        source_key=body.source_key,
        parent_path=body.parent_path,
        name=body.name,
        actor_user_id=_actor_user_id(user),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )


@router.post("/files/rename")
def api_rename_in_storage(
    request: Request,
    body: FileRenameIn,
    user: CurrentUser = Depends(get_current_user_scoped),
    _: None = Depends(require_permissions_scoped(TASK_WRITE)),
) -> dict[str, Any]:
    return organize_hub_short_session.rename_in_storage_short_session(
        source_key=body.source_key,
        path=body.path,
        fid=body.fid,
        new_name=body.new_name,
        actor_user_id=_actor_user_id(user),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )


@router.post("/files/evict-ghost")
def api_evict_ghost(
    request: Request,
    body: FileEvictGhostIn,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(require_permissions(TASK_WRITE)),
) -> dict[str, Any]:
    res = file_manager.evict_ghost_cache_entry(db, source_key=body.source_key, path=body.path)
    audit.write_audit_log(
        db,
        actor_user_id=_actor_user_id(user),
        action="organize_hub.files.evict_ghost",
        target_type="storage",
        target_id=f"{body.source_key}:{body.path}"[:120],
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok")),
    )
    db.commit()
    return res


@router.post("/files/delete-preview")
def api_preview_storage_delete(
    body: FileDeletePreviewIn,
    db: Session = Depends(get_db),
    _: CurrentUser = Depends(require_permissions(TASK_READ)),
) -> dict[str, Any]:
    return organize_hub_short_session.preview_storage_delete(
        db,
        source_key=body.source_key,
        items=[it.model_dump() for it in body.items],
        mode=body.mode,
    )


@router.post("/files/delete")
def api_execute_storage_delete(
    request: Request,
    body: FileDeleteExecuteIn,
    user: CurrentUser = Depends(get_current_user_scoped),
    _: None = Depends(require_permissions_scoped(TASK_WRITE)),
) -> dict[str, Any]:
    return organize_hub_short_session.execute_storage_delete_short_session(
        preview_token=body.preview_token, truncated=body.truncated,
        source_key=body.source_key,
        items=[it.model_dump() for it in body.items],
        mode=body.mode,
        pause_related_tasks=body.pause_related_tasks,
        allow_permanent_delete=body.allow_permanent_delete,
        actor_username=_actor_username(user),
        actor_user_id=_actor_user_id(user),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )
