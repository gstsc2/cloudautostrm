"""v2.39.12: 整理中心统一 API（整理记录总账 + 三档防复活删除 + 全站手动整理 + 统一文件管理）。

路由统一挂在 `/api/organize-hub` 下：
- 读：TASK_READ
- 写（删除/整理/建目录/重命名/清幽灵缓存）：TASK_WRITE
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, require_permissions
from app.core.net_safety import get_client_ip
from app.core.permissions import TASK_READ, TASK_WRITE
from app.db.session import get_db
from app.services import audit, file_manager, media_sync_hooks, organize_records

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
    record_ids: list[str] = Field(default_factory=list)
    mode: Literal["record_only", "record_and_media", "thorough"] = "record_only"
    pause_related_tasks: bool = True


class ManualOrganizeItemIn(BaseModel):
    path: str = ""
    origin_path: str = ""
    name: str = ""
    origin_name: str = ""
    fid: str = ""
    record_id: str = ""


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
    sync_strm: bool = True
    scrape_nfo: bool = True
    save_as_identify_word: bool = False
    identify_word_pattern: str = ""
    items: list[ManualOrganizeItemIn] = Field(default_factory=list)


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
    name: str = ""
    fid: str = ""
    is_dir: bool = False


class FileDeletePreviewIn(BaseModel):
    source_key: str
    items: list[FileDeleteItemIn] = Field(default_factory=list)
    mode: Literal["record_only", "record_and_media", "thorough"] = "record_and_media"


class FileDeleteExecuteIn(BaseModel):
    source_key: str
    items: list[FileDeleteItemIn] = Field(default_factory=list)
    mode: Literal["record_only", "record_and_media", "thorough"] = "record_and_media"
    pause_related_tasks: bool = True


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
        group_by=group_by,
        page=page,
        page_size=page_size,
    )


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
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(require_permissions(TASK_WRITE)),
) -> dict[str, Any]:
    res = organize_records.execute_thorough_delete(
        db,
        record_ids=body.record_ids,
        mode=body.mode,
        pause_related_tasks=body.pause_related_tasks,
        deleted_by=_actor_username(user),
        defer_media_sync=True,
    )
    pending_sync = res.pop("_media_sync_payload", None)
    audit.write_audit_log(
        db,
        actor_user_id=_actor_user_id(user),
        action=f"organize_hub.records.delete.{body.mode}",
        target_type="organize_records",
        target_id=",".join(body.record_ids[:5]),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok")),
    )
    db.commit()
    if isinstance(pending_sync, dict):
        media_sync_hooks.sync_after_storage_mutation(db, **pending_sync)
    return res


@router.get("/library-index")
def api_get_library_status_index(
    db: Session = Depends(get_db),
    _: CurrentUser = Depends(require_permissions(TASK_READ)),
) -> dict[str, Any]:
    """v2.39.13: 返回已入库 & 追更中 TMDB 索引，供发现页展示绿色已入库对勾与隐藏已入库过滤。"""
    return organize_records.build_library_status_index(db)


# ---------------------------------------------------------------------------
# 2. 全站统一「手动整理」抽屉引擎（预览 + 执行）
# ---------------------------------------------------------------------------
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
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(require_permissions(TASK_WRITE)),
) -> dict[str, Any]:
    res = organize_records.apply_manual_organize(
        db,
        body.model_dump(),
        actor=_actor_username(user),
        defer_media_sync=True,
    )
    pending_sync = res.pop("_media_sync_payload", None)
    audit.write_audit_log(
        db,
        actor_user_id=_actor_user_id(user),
        action="organize_hub.manual_organize.apply",
        target_type=body.storage_kind,
        target_id=str(body.account_id or body.account_name or "local"),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok")),
    )
    db.commit()
    if isinstance(pending_sync, dict):
        media_sync_hooks.sync_after_storage_mutation(db, **pending_sync)
    return res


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
    db: Session = Depends(get_db),
    _: CurrentUser = Depends(require_permissions(TASK_READ)),
) -> dict[str, Any]:
    res = file_manager.browse_storage_dir(db, source_key=source_key, path=path, refresh=refresh)
    if refresh or not res.get("from_cache"):
        db.commit()
    return res


@router.get("/files/search")
def api_search_storage_files(
    source_key: str = Query(..., min_length=2, max_length=120),
    path: str = Query(default="", max_length=1000),
    q: str = Query(default="", max_length=200),
    case_sensitive: bool = Query(default=False),
    cloud_live: bool = Query(default=False),
    db: Session = Depends(get_db),
    _: CurrentUser = Depends(require_permissions(TASK_READ)),
) -> dict[str, Any]:
    return file_manager.search_storage_files(
        db,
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
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(require_permissions(TASK_WRITE)),
) -> dict[str, Any]:
    res = file_manager.mkdir_in_storage(
        db,
        source_key=body.source_key,
        parent_path=body.parent_path,
        name=body.name,
    )
    audit.write_audit_log(
        db,
        actor_user_id=_actor_user_id(user),
        action="organize_hub.files.mkdir",
        target_type="storage",
        target_id=f"{body.source_key}:{res.get('path') or body.name}"[:120],
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok")),
    )
    db.commit()
    return res


@router.post("/files/rename")
def api_rename_in_storage(
    request: Request,
    body: FileRenameIn,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(require_permissions(TASK_WRITE)),
) -> dict[str, Any]:
    res = file_manager.rename_in_storage(
        db,
        source_key=body.source_key,
        path=body.path,
        fid=body.fid,
        new_name=body.new_name,
        defer_media_sync=True,
    )
    pending_sync = res.pop("_media_sync_payload", None)
    audit.write_audit_log(
        db,
        actor_user_id=_actor_user_id(user),
        action="organize_hub.files.rename",
        target_type="storage",
        target_id=f"{body.source_key}:{body.path}"[:120],
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok")),
    )
    db.commit()
    if isinstance(pending_sync, dict):
        media_sync_hooks.sync_after_storage_mutation(db, **pending_sync)
    return res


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
    return file_manager.preview_storage_delete(
        db,
        source_key=body.source_key,
        items=[it.model_dump() for it in body.items],
        mode=body.mode,
    )


@router.post("/files/delete")
def api_execute_storage_delete(
    request: Request,
    body: FileDeleteExecuteIn,
    db: Session = Depends(get_db),
    user: CurrentUser = Depends(require_permissions(TASK_WRITE)),
) -> dict[str, Any]:
    res = file_manager.execute_storage_delete(
        db,
        source_key=body.source_key,
        items=[it.model_dump() for it in body.items],
        mode=body.mode,
        pause_related_tasks=body.pause_related_tasks,
        deleted_by=_actor_username(user),
        defer_media_sync=True,
    )
    pending_sync = res.pop("_media_sync_payload", None)
    audit.write_audit_log(
        db,
        actor_user_id=_actor_user_id(user),
        action=f"organize_hub.files.delete.{body.mode}",
        target_type="storage",
        target_id=f"{body.source_key}:{len(body.items)}"[:120],
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok")),
    )
    db.commit()
    if isinstance(pending_sync, dict):
        media_sync_hooks.sync_after_storage_mutation(db, **pending_sync)
    return res
