from __future__ import annotations

import asyncio
import posixpath

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.core.deps import (
    CurrentUser,
    get_current_user,
    require_any_permission,
    require_permissions_scoped,
)
from app.core.net_safety import get_client_ip
from app.core.permissions import SYNC_READ, SYNC_WRITE, TASK_READ, TASK_WRITE
from app.db.session import get_db, session_scope
from app.schemas.path_browse import PathBrowseIn, PathBrowseItemOut, PathBrowseOut, PathBrowsePathOut
from app.schemas.openlist_settings import (
    OpenListConfigOut,
    OpenListConfigUpdateIn,
    OpenListDrivePluginStatusOut,
    OpenListEscapeHatchTestIn,
    OpenListEscapeHatchTestOut,
    OpenListMountListIn,
    OpenListMountListOut,
)
from app.services import audit, pro_engine_bridge as _pro
from app.services.openlist_drive_plugin import get_openlist_drive_plugin_status, list_openlist_mounts
from app.services.openlist_client_factory import get_openlist_client
from app.services.openlist_settings import (
    get_openlist_fallback_mappings,
    get_openlist_setting_readonly,
    load_openlist_config,
    test_openlist_escape_hatch_scoped,
    update_openlist_setting,
)
import logging
logger = logging.getLogger(__name__)


router = APIRouter()


@router.get("/config", response_model=OpenListConfigOut, dependencies=[Depends(require_any_permission(TASK_READ, SYNC_READ))])
def get_openlist_config(db: Session = Depends(get_db)) -> OpenListConfigOut:
    """纯只读查询 OpenList 配置（零隐式 INSERT/flush，支持 TASK_READ 或 SYNC_READ）。"""
    item = get_openlist_setting_readonly(db)
    if item is None:
        return OpenListConfigOut(
            url=None,
            has_token=False,
            fallback_mappings=get_openlist_fallback_mappings(db),
            fallback_pro_licensed=bool(_pro.enabled("openlist")),
        )
    data = load_openlist_config(item, db=db)
    return OpenListConfigOut(**data)


@router.patch("/config", response_model=OpenListConfigOut, dependencies=[Depends(require_any_permission(TASK_WRITE, SYNC_WRITE))])
def patch_openlist_config(
    request: Request,
    payload: OpenListConfigUpdateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OpenListConfigOut:
    item = update_openlist_setting(db, payload=payload.model_dump(exclude_unset=True))
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="openlist.config.update",
        target_type="openlist_setting",
        target_id="config",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    db.refresh(item)
    data = load_openlist_config(item, db=db)
    return OpenListConfigOut(**data)


def _bool_is_dir(payload: dict) -> bool:
    if payload.get("is_dir") is not None:
        return bool(payload.get("is_dir"))
    if payload.get("isDir") is not None:
        return bool(payload.get("isDir"))
    if payload.get("isdir") is not None:
        return str(payload.get("isdir")) in ("1", "true", "True")
    if payload.get("dir") is not None:
        return bool(payload.get("dir"))
    if payload.get("type") in ("folder", "dir"):
        return True
    if payload.get("type") in ("file",):
        return False
    if payload.get("kind") in ("folder", "dir", "directory"):
        return True
    if payload.get("kind") in ("file",):
        return False
    return False


def _pick_name(payload: dict) -> str:
    return str(payload.get("name") or payload.get("file_name") or payload.get("fileName") or payload.get("title") or "")


def _pick_updated_at(payload: dict):
    return payload.get("updated_at") or payload.get("modified_at") or payload.get("mtime") or payload.get("updatedAt")


def _pick_size(payload: dict) -> int | None:
    value = payload.get("size")
    if value is None:
        return None
    try:
        return int(value)
    except Exception as _exc:
        logger.debug("handled exception at api/routes/openlist_settings.py:87: %s", _exc)
        return None


@router.post("/browse", response_model=PathBrowseOut, dependencies=[Depends(require_permissions_scoped(SYNC_READ))])
def post_openlist_browse(payload: PathBrowseIn) -> PathBrowseOut:
    with session_scope(auto_commit=False) as sdb:
        client = get_openlist_client(sdb)

    raw_path = str(payload.path or "").strip() or "/"
    normalized = "/" + posixpath.normpath(raw_path).lstrip("/")
    if normalized != "/" and normalized.endswith("/"):
        normalized = normalized.rstrip("/")

    segments = [s for s in normalized.split("/") if s]
    accum: list[PathBrowsePathOut] = []
    for i, name in enumerate(segments):
        p = "/" + "/".join(segments[: i + 1])
        accum.append(PathBrowsePathOut(name=name, path=p))

    try:
        resp = client.fs_list(normalized, refresh=bool(payload.refresh), page=1, per_page=int(payload.max_items))
    except Exception as exc:
        logger.debug("post_openlist_browse failed path=%s err=%s", normalized, exc)
        return PathBrowseOut(dir_path=normalized, exists=False, paths=accum, items=[])

    data = resp.get("data") if isinstance(resp, dict) else None
    raw_items = None
    if isinstance(data, dict):
        raw_items = data.get("content") or data.get("items") or data.get("list") or data.get("files")
    if raw_items is None and isinstance(resp, dict):
        raw_items = resp.get("content") or resp.get("items") or resp.get("list") or resp.get("files")
    if not isinstance(raw_items, list):
        raw_items = []

    items: list[PathBrowseItemOut] = []
    for it in raw_items[: int(payload.max_items)]:
        if not isinstance(it, dict):
            continue
        name = _pick_name(it).strip()
        if not name or name in {".", ".."}:
            continue
        is_dir = _bool_is_dir(it)
        full = posixpath.join(normalized.rstrip("/") or "/", name)
        if not full.startswith("/"):
            full = "/" + full
        items.append(
            PathBrowseItemOut(
                name=name,
                path=full,
                is_dir=is_dir,
                updated_at=_pick_updated_at(it),
                size=_pick_size(it),
            )
        )

    items.sort(key=lambda x: (not x.is_dir, x.name.lower()))
    return PathBrowseOut(dir_path=normalized, exists=True, paths=accum, items=items)


@router.post(
    "/test-escape-hatch",
    response_model=OpenListEscapeHatchTestOut,
    dependencies=[Depends(require_permissions_scoped(TASK_WRITE))],
)
async def post_openlist_test_escape_hatch(payload: OpenListEscapeHatchTestIn) -> OpenListEscapeHatchTestOut:
    """v3.3.0 WP-8: 测试 OpenList 连通性与播放兜底回退映射可读性（强制 TASK_WRITE，零 Depends(get_db) 跨外网 I/O）。"""
    result = await asyncio.to_thread(
        test_openlist_escape_hatch_scoped,
        url=payload.url,
        token=payload.token,
        fallback_mappings=payload.fallback_mappings,
    )
    return OpenListEscapeHatchTestOut(**result)


@router.get("/drive-plugin", response_model=OpenListDrivePluginStatusOut, dependencies=[Depends(require_any_permission(TASK_READ, SYNC_READ))])
def get_openlist_drive_plugin(db: Session = Depends(get_db)) -> OpenListDrivePluginStatusOut:
    """v3.2.0：OpenList 边缘网盘驱动双轨状态（恒返 200；ENABLE_OPENLIST_DRIVE_PLUGIN=0 时零读库双 False）。"""
    return OpenListDrivePluginStatusOut(**get_openlist_drive_plugin_status(db=db))


@router.post("/drive-plugin/list-mounts", response_model=OpenListMountListOut, dependencies=[Depends(require_permissions_scoped(TASK_WRITE))])
async def post_openlist_drive_plugin_list_mounts(payload: OpenListMountListIn) -> OpenListMountListOut:
    """零长 DB 会话探测 OpenList 顶层挂载目录并执行 /dav/ 自挂载回环探针（插件未启用时返 404）。"""
    result = await asyncio.to_thread(
        list_openlist_mounts,
        base_url=payload.base_url,
        token=payload.token,
        username=payload.username,
        password=payload.password,
        account_id=payload.account_id,
    )
    return OpenListMountListOut(**result)
