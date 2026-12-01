import json
import logging
import os
import queue
import threading
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Body, Depends, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
import re
from sqlalchemy import and_, func, or_, select, update as sa_update
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, get_current_user_scoped, require_permissions, require_permissions_scoped
from app.core.errors import bad_request, not_found
from app.core.permissions import TASK_READ, TASK_RUN, TASK_WRITE
from app.core.settings import settings
from app.db.session import get_db
from app.db.session import SessionLocal
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.extensions.runtime.account_manager import DatabaseAccountManager
from app.extensions.runtime.execution_log import ExecutionLog
from app.extensions.runtime.magic_rename import MagicRename
from app.models.drive_account import DriveAccount
from app.models.sync_task_drama_link import SyncTaskDramaLink
from app.models.task import Task
from app.models.task_savepath_snapshot import TaskSavepathSnapshot
from app.models.tmdb_media_cache import TMDBMediaCache
from app.extensions.runtime.task_scheduler import task_scheduler_manager
from app.extensions.runtime.task_executor import TaskExecutor
from app.schemas.task_browse import (
    DriveBrowseIn,
    DriveBrowseOut,
    DriveMkdirIn,
    DriveMkdirOut,
    SharePreviewBatchIn,
    SharePreviewBatchItemOut,
    SharePreviewBatchOut,
    SharePreviewIn,
    SharePreviewItemOut,
    SharePreviewOut,
)
from app.schemas.task_magic_regex import MagicRegexOut, MagicRegexRuleOut
from app.schemas.task_scheduler import TaskSchedulerSettingOut, TaskSchedulerSettingUpdateIn
from app.schemas.task import (
    SavepathSnapshotSyncItemOut,
    SavepathSnapshotSyncOut,
    StopCompletedDramaTasksOut,
    TaskCreateIn,
    TaskExecutionOut,
    TaskOut,
    TaskShareUrlActivateIn,
    TaskShareUrlOut,
    TaskShareUrlsCheckIn,
    TaskShareUrlsCheckItemOut,
    TaskShareUrlsCheckOut,
    TaskStatusIn,
    TaskUpdateIn,
)
from app.schemas.resource_search import TaskSuggestionListOut, TaskSuggestionVerifyIn, TaskSuggestionVerifyOut
from app.schemas.task_repair import RepairBannedTasksOut
from app.services import audit
from app.services.notifications.sender import send_runtime
from app.services.notifications.task_notify import DRAMA_NOTIFY_TITLE, build_task_section
from app.services.drama_linked_pipeline import run_drama_linked_pipeline
from app.services.sync_task_triggers import should_trigger_linked_sync_for_drama_execution, trigger_sync_tasks_by_sync_uids
from app.services.share_preview_batch import cache_clear as _preview_batch_cache_clear
from app.services.share_preview_batch import preview_share_batch
from app.services.drive_browse import browse_drive_directory
from app.services.drama_update_progress import apply_library_fallback, build_drama_update_progress
from app.services.drama_share_repair import repair_banned_drama_tasks
from app.services.task_scheduler import get_or_create_task_scheduler_setting, update_task_scheduler_setting
from app.services.task_share_links import check_task_share_links, load_share_links, promote_link
from app.services.resource_search import fetch_task_suggestions, verify_task_suggestions
from app.services.tasks import create_task, delete_task, get_task, list_tasks_recent_executions, set_task_enabled, update_task
from app.services.tmdb_settings import get_or_create_tmdb_setting, get_tmdb_runtime_config

router = APIRouter()
logger = logging.getLogger(__name__)


def _share_preview_batch_cache_clear() -> None:
    _preview_batch_cache_clear()


def _execution_out(item) -> TaskExecutionOut:
    return TaskExecutionOut(
        id=item.id,
        task_id=item.task_id,
        status=item.status,
        started_at=item.started_at,
        finished_at=item.finished_at,
        tree_summary=item.tree_summary,
        message=item.message,
        stage=getattr(item, "stage", None),
        run_log=getattr(item, "run_log", None),
        adapter_snapshot=json.loads(item.adapter_snapshot) if item.adapter_snapshot else {},
        plugins_snapshot=json.loads(item.plugins_snapshot) if item.plugins_snapshot else [],
    )


def _tmdb_lang_pair(db: Session) -> tuple[str, str]:
    cfg = get_tmdb_runtime_config(get_or_create_tmdb_setting(db))
    language = str(cfg.get("language") or "zh-CN").strip() or "zh-CN"
    poster_language = str(cfg.get("poster_language") or "zh-CN").strip() or "zh-CN"
    return language, poster_language


def _tmdb_cache_key(item) -> tuple[str, int] | None:
    tmdb_id = getattr(item, "tmdb_id", None)
    if tmdb_id is None:
        return None
    try:
        tid = int(tmdb_id)
    except Exception as exc:
        logger.debug("_tmdb_cache_key parse failed tmdb_id=%r: %s", tmdb_id, exc)
        return None
    if tid <= 0:
        return None
    mt = str(getattr(item, "tmdb_media_type", None) or "").strip().lower()
    if mt not in ("movie", "tv"):
        return None
    return mt, tid


def _load_tmdb_status_map(db: Session, items: list[object]) -> dict[tuple[str, int], str | None]:
    keys: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for item in items:
        key = _tmdb_cache_key(item)
        if key is None or key in seen:
            continue
        seen.add(key)
        keys.append(key)
    if not keys:
        return {}

    language, poster_language = _tmdb_lang_pair(db)
    tv_ids = [tid for mt, tid in keys if mt == "tv"]
    movie_ids = [tid for mt, tid in keys if mt == "movie"]
    conds = []
    if tv_ids:
        conds.append(and_(TMDBMediaCache.media_type == "tv", TMDBMediaCache.tmdb_id.in_(tv_ids)))
    if movie_ids:
        conds.append(and_(TMDBMediaCache.media_type == "movie", TMDBMediaCache.tmdb_id.in_(movie_ids)))
    if not conds:
        return {}

    rows = (
        db.execute(
            select(TMDBMediaCache.media_type, TMDBMediaCache.tmdb_id, TMDBMediaCache.status)
            .where(TMDBMediaCache.language == language, TMDBMediaCache.poster_language == poster_language, or_(*conds))
            .order_by(TMDBMediaCache.updated_at.desc())
        )
        .all()
    )
    out: dict[tuple[str, int], str | None] = {}
    for mt, tid, status in rows:
        key = (str(mt or "").strip().lower(), int(tid))
        if key not in out:
            out[key] = str(status or "").strip() or None
    return out


def _load_tmdb_payload_map(db: Session, items: list[object]) -> dict[tuple[str, int], dict[str, object] | None]:
    keys: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for item in items:
        if str(getattr(item, "task_type", "") or "") != "drama":
            continue
        key = _tmdb_cache_key(item)
        if key is None or key in seen:
            continue
        if key[0] != "tv":
            continue
        seen.add(key)
        keys.append(key)
    if not keys:
        return {}

    language, poster_language = _tmdb_lang_pair(db)
    tv_ids = [tid for mt, tid in keys if mt == "tv"]
    if not tv_ids:
        return {}

    rows = (
        db.execute(
            select(TMDBMediaCache.media_type, TMDBMediaCache.tmdb_id, TMDBMediaCache.payload_json)
            .where(
                TMDBMediaCache.media_type == "tv",
                TMDBMediaCache.tmdb_id.in_(tv_ids),
                TMDBMediaCache.language == language,
                TMDBMediaCache.poster_language == poster_language,
            )
            .order_by(TMDBMediaCache.updated_at.desc())
        )
        .all()
    )
    out: dict[tuple[str, int], dict[str, object] | None] = {}
    for mt, tid, payload in rows:
        key = (str(mt or "").strip().lower(), int(tid))
        if key in out:
            continue
        if not payload:
            out[key] = None
            continue
        try:
            parsed = json.loads(payload)
        except Exception:
            parsed = None
        out[key] = parsed if isinstance(parsed, dict) else None
    return out


def _load_savepath_snapshot_map(db: Session, items: list[object]) -> dict[str, TaskSavepathSnapshot]:
    task_uids: list[str] = []
    seen: set[str] = set()
    for item in items:
        if str(getattr(item, "task_type", "") or "") != "drama":
            continue
        uid = str(getattr(item, "task_uid", "") or "").strip()
        if not uid or uid in seen:
            continue
        seen.add(uid)
        task_uids.append(uid)
    if not task_uids:
        return {}
    try:
        rows = (
            db.execute(select(TaskSavepathSnapshot).where(TaskSavepathSnapshot.task_uid.in_(task_uids)))
            .scalars()
            .all()
        )
    except Exception as exc:
        logger.debug("load TaskSavepathSnapshot failed: %s", exc)
        return {}
    return {str(r.task_uid): r for r in rows if getattr(r, "task_uid", None)}


def _get_tmdb_status(db: Session, mt: str, tid: int) -> str | None:
    language, poster_language = _tmdb_lang_pair(db)
    row = (
        db.execute(
            select(TMDBMediaCache.status)
            .where(
                TMDBMediaCache.media_type == mt,
                TMDBMediaCache.tmdb_id == tid,
                TMDBMediaCache.language == language,
                TMDBMediaCache.poster_language == poster_language,
            )
            .order_by(TMDBMediaCache.updated_at.desc())
            .limit(1)
        )
        .first()
    )
    if row is None:
        return None
    status = str(row[0] or "").strip()
    return status or None


def _load_sync_task_uids_map(db: Session, items: list[object]) -> dict[str, list[str]]:
    task_uids = [str(getattr(item, "task_uid", "") or "").strip() for item in items]
    task_uids = [uid for uid in task_uids if uid]
    if not task_uids:
        return {}
    rows = (
        db.execute(
            select(SyncTaskDramaLink.task_uid, SyncTaskDramaLink.sync_task_uid)
            .where(SyncTaskDramaLink.task_uid.in_(task_uids))
            .order_by(SyncTaskDramaLink.task_uid.asc(), SyncTaskDramaLink.sort_order.asc(), SyncTaskDramaLink.sync_task_uid.asc())
        )
        .all()
    )
    result: dict[str, list[str]] = {uid: [] for uid in task_uids}
    for task_uid, sync_task_uid in rows:
        uid = str(task_uid or "").strip()
        sync_uid = str(sync_task_uid or "").strip()
        if not uid or not sync_uid:
            continue
        result.setdefault(uid, []).append(sync_uid)
    return result


_MOVIE_ENDED_STATUSES = {"released"}
_MOVIE_PENDING_STATUSES = {"in production", "post production", "planned", "rumored"}


def _derive_is_ended(media_type: str | None, tmdb_status: str | None) -> bool | None:
    """R2-112: 电视剧：Ended/Canceled 为完结；电影：Released 为完结；未知返回 None。"""
    mt = (media_type or "").strip().lower()
    st = (tmdb_status or "").strip().lower()
    if not st:
        return None
    if mt == "tv":
        return st in {"ended", "canceled"}
    if mt == "movie":
        if st in _MOVIE_ENDED_STATUSES:
            return True
        if st in _MOVIE_PENDING_STATUSES:
            return False
        return False
    return None


def _task_has_transferred_history(item: Any) -> bool:
    raw_hist = getattr(item, "transferred_history_json", None)
    if not raw_hist:
        return False
    try:
        obj = json.loads(str(raw_hist))
        if isinstance(obj, (list, dict)):
            return len(obj) > 0
    except Exception as exc:
        logger.debug("parse transferred_history_json failed: %s", exc)
    return False


def _compute_subscription_completed(
    item: Any,
    *,
    tmdb_is_ended: bool | None,
    drama_update_progress: Any,
    extra: dict[str, Any],
    raw_executions: list[Any],
    saved_files_count: int = 0,
) -> bool:
    """v2.37.7: 区分「TMDB 作品已上映/已完结」与「本订阅任务确实已转存/追平完成」，
    防止未搜到链接或未实际转存的新建任务误进「已完结」分组。"""
    ended_flag = bool(tmdb_is_ended is True or extra.get("ended") is True)
    if not ended_flag:
        return False
    mt = str(getattr(item, "tmdb_media_type", "") or extra.get("media_type") or "").strip().lower()
    if mt == "movie":
        has_success_exec = any(str(getattr(x, "status", "") or "").lower() == "success" for x in (raw_executions or []))
        return bool(saved_files_count > 0 or _task_has_transferred_history(item) or has_success_exec)
    if mt == "tv":
        if drama_update_progress is not None and getattr(drama_update_progress, "available", False):
            return bool(getattr(drama_update_progress, "is_latest", False))
        return False
    return bool(extra.get("ended") is True and _task_has_transferred_history(item))


def _task_out(
    db: Session,
    item,
    *,
    tmdb_status_map: dict[tuple[str, int], str | None] | None = None,
    tmdb_payload_map: dict[tuple[str, int], dict[str, object] | None] | None = None,
    snapshot_map: dict[str, TaskSavepathSnapshot] | None = None,
    sync_task_uids_map: dict[str, list[str]] | None = None,
    library_eps_map: dict[str, list[int]] | None = None,
) -> TaskOut:
    raw_executions = list(getattr(item, "executions", None) or [])
    raw_executions.sort(key=lambda x: x.started_at or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    task_uid = str(getattr(item, "task_uid", "") or "").strip()
    sync_task_uids = list((sync_task_uids_map or {}).get(task_uid, []))
    if sync_task_uids_map is None and task_uid:
        sync_task_uids = [
            str(x)
            for x in db.execute(
                select(SyncTaskDramaLink.sync_task_uid)
                .where(SyncTaskDramaLink.task_uid == task_uid)
                .order_by(SyncTaskDramaLink.sort_order.asc())
            ).scalars().all()
            if str(x or "").strip()
        ]

    tmdb_status: str | None = None
    tmdb_is_ended: bool | None = None
    drama_update_progress = None
    key = _tmdb_cache_key(item)
    if key is not None:
        tmdb_status = tmdb_status_map.get(key) if isinstance(tmdb_status_map, dict) else _get_tmdb_status(db, key[0], key[1])
        if tmdb_status is not None:
            tmdb_is_ended = _derive_is_ended(key[0], tmdb_status)
        if (
            key[0] == "tv"
            and str(getattr(item, "task_type", "") or "") == "drama"
            and isinstance(tmdb_payload_map, dict)
            and isinstance(snapshot_map, dict)
        ):
            snapshot = snapshot_map.get(str(getattr(item, "task_uid", "") or "").strip())
            if snapshot:
                drama_update_progress = build_drama_update_progress(
                    tmdb_details=tmdb_payload_map.get(key),
                    snapshot=snapshot,
                )
                eps_map = library_eps_map
                if eps_map is None:
                    # 详情/单条返回路径：按需补齐（只在快照缺集数时才有额外查询）
                    if not drama_update_progress.available:
                        eps_map = _load_library_eps_map(db, [item], tmdb_payload_map)
                    else:
                        eps_map = {}
                if isinstance(eps_map, dict):
                    drama_update_progress = apply_library_fallback(
                        drama_update_progress,
                        library_episode_numbers=eps_map.get(str(getattr(item, "task_uid", "") or "").strip()),
                    )

    parsed_extra = json.loads(item.extra_json) if item.extra_json else {}
    subscription_completed = _compute_subscription_completed(
        item,
        tmdb_is_ended=tmdb_is_ended,
        drama_update_progress=drama_update_progress,
        extra=parsed_extra if isinstance(parsed_extra, dict) else {},
        raw_executions=raw_executions,
    )

    return TaskOut(
        id=item.id,
        task_uid=item.task_uid,
        task_type=item.task_type,
        taskname=item.taskname,
        shareurl=item.shareurl,
        savepath=item.savepath,
        sync_task_uids=sync_task_uids,
        pattern=item.pattern,
        replace=item.replace,
        enddate=item.enddate,
        ignore_extension=item.ignore_extension,
        sort_index=item.sort_index,
        startfid=item.startfid,
        account_name=item.account_name,
        update_subdir=item.update_subdir,
        shareurl_ban=getattr(item, "shareurl_ban", None),
        shareurls=[
            TaskShareUrlOut(
                url=link["url"],
                status=str(link.get("status") or "unknown"),
                reason=link.get("reason"),
                last_checked_at=link.get("last_checked_at"),
                added_at=link.get("added_at"),
                source=link.get("source"),
                is_active=link["url"] == str(item.shareurl or "").strip(),
            )
            for link in load_share_links(item)
        ],
        tmdb_id=getattr(item, "tmdb_id", None),
        tmdb_media_type=getattr(item, "tmdb_media_type", None),
        tmdb_status=tmdb_status,
        tmdb_is_ended=tmdb_is_ended,
        subscription_completed=subscription_completed,
        drama_update_progress=drama_update_progress,
        enabled=item.enabled,
        addition=json.loads(item.addition_json) if item.addition_json else {},
        extra=parsed_extra,
        executions=[_execution_out(x) for x in raw_executions[:3]],
        created_at=item.created_at,
        updated_at=item.updated_at,
    )


def _load_library_eps_map(db: Session, items: list[object], tmdb_payload_map: dict | None) -> dict[str, list[int]]:
    """批量计算「每个追剧任务在媒体库里已入库的集号」，用于快照为空时的进度兜底。"""
    out: dict[str, list[int]] = {}
    candidates = [
        it
        for it in items
        if str(getattr(it, "task_type", "") or "") == "drama"
        and str(getattr(it, "tmdb_media_type", "") or "") == "tv"
    ]
    if not candidates:
        return out
    from app.services.drama_update_progress import compute_task_library_progress, load_library_video_cache_rows

    try:
        video_rows, acc_id_by_name = load_library_video_cache_rows(db)
    except Exception as exc:  # noqa: BLE001 - 兜底信息缺失不应影响任务列表
        logger.warning("加载媒体库缓存失败，跳过追剧进度兜底：%s", exc)
        return out
    for it in candidates:
        key = _tmdb_cache_key(it)
        tmdb_payload = tmdb_payload_map.get(key) if (key and isinstance(tmdb_payload_map, dict)) else None
        extra: dict = {}
        raw_extra = getattr(it, "extra_json", None)
        if raw_extra:
            try:
                parsed = json.loads(raw_extra)
                if isinstance(parsed, dict):
                    extra = parsed
            except Exception as exc:  # noqa: BLE001 - 脏数据不应影响列表
                logger.warning("任务 %s 的 extra_json 解析失败：%s", getattr(it, "id", ""), exc)
        try:
            prog = compute_task_library_progress(
                task=it,
                tmdb_payload=tmdb_payload if isinstance(tmdb_payload, dict) else None,
                extra=extra,
                video_rows=video_rows,
                acc_id_by_name=acc_id_by_name,
            )
        except Exception as exc:  # noqa: BLE001 - 单个任务失败不影响其它任务
            logger.warning("任务 %s 追剧进度兜底计算失败：%s", getattr(it, "id", ""), exc)
            continue
        eps = prog.get("saved_episode_numbers") or []
        if eps:
            out[str(getattr(it, "task_uid", "") or "").strip()] = [int(n) for n in eps]
    return out


def _scheduler_out(item) -> TaskSchedulerSettingOut:
    return TaskSchedulerSettingOut(enabled=item.enabled, crontab=item.crontab, timezone=item.timezone)


def _pick_default_account_name(db: Session, drive_type: str) -> str | None:
    active = (
        db.execute(
            select(DriveAccount)
            .where(DriveAccount.enabled.is_(True), DriveAccount.drive_type == drive_type, DriveAccount.runtime_status == "active")
            .order_by(DriveAccount.is_default.desc(), DriveAccount.id.asc())
        )
        .scalars()
        .first()
    )
    if active is not None:
        return active.name
    fallback = (
        db.execute(
            select(DriveAccount)
            .where(DriveAccount.enabled.is_(True), DriveAccount.drive_type == drive_type)
            .order_by(DriveAccount.is_default.desc(), DriveAccount.id.asc())
        )
        .scalars()
        .first()
    )
    return None if fallback is None else fallback.name


def _pick_any_default_account(db: Session) -> DriveAccount | None:
    active = (
        db.execute(
            select(DriveAccount)
            .where(DriveAccount.enabled.is_(True), DriveAccount.runtime_status == "active")
            .order_by(DriveAccount.is_default.desc(), DriveAccount.id.asc())
        )
        .scalars()
        .first()
    )
    if active is not None:
        return active
    return (
        db.execute(select(DriveAccount).where(DriveAccount.enabled.is_(True)).order_by(DriveAccount.is_default.desc(), DriveAccount.id.asc()))
        .scalars()
        .first()
    )


def _get_active_account(db: Session, account_name: str) -> DriveAccount | None:
    name = str(account_name or "").strip()
    if not name:
        return None
    active = (
        db.execute(
            select(DriveAccount).where(
                DriveAccount.enabled.is_(True),
                DriveAccount.name == name,
                DriveAccount.runtime_status == "active",
            )
        )
        .scalars()
        .first()
    )
    if active is not None:
        return active
    return (
        db.execute(select(DriveAccount).where(DriveAccount.enabled.is_(True), DriveAccount.name == name))
        .scalars()
        .first()
    )


@router.get('/magic-regex', response_model=MagicRegexOut, dependencies=[Depends(require_permissions(TASK_READ))])
def list_magic_regex(db: Session = Depends(get_db)) -> MagicRegexOut:
    from app.services.magic_regex import list_enabled_effective_rules_for_picker

    rules = [
        MagicRegexRuleOut(key=item["key"], label=item.get("label"), pattern=item.get("pattern") or "", replace=item.get("replace") or "")
        for item in list_enabled_effective_rules_for_picker(db)
    ]
    return MagicRegexOut(rules=rules)


@router.get("/suggestions", response_model=TaskSuggestionListOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_task_suggestions(
    q: str = "",
    d: int = 0,
    drive_type: str = "",
    drive_types: str = "",
    sources: str = "",
    refresh: bool = False, force: bool = False,
    db: Session = Depends(get_db),
) -> TaskSuggestionListOut:
    try:
        dt = str(drive_type or "").strip() or None
        dts = str(drive_types or "").strip() or None
        src = str(sources or "").strip() or None
        items, changed, msg = fetch_task_suggestions(
            db, keyword=q, deep=d, drive_type=dt, drive_types=dts, sources=src, refresh=refresh, force=force
        )
        if changed:
            db.commit()
        return TaskSuggestionListOut(success=True, data=items, message=msg)
    except Exception as e:
        from app.core.net_safety import humanize_adapter_error

        # R2-38: 异常必须明确返回 success=False，不再包装成成功空列表
        return TaskSuggestionListOut(success=False, message=humanize_adapter_error(e), data=[])


@router.post("/suggestions/verify", response_model=TaskSuggestionVerifyOut, dependencies=[Depends(require_permissions(TASK_READ))])
def post_verify_task_suggestions(payload: TaskSuggestionVerifyIn, db: Session = Depends(get_db)) -> TaskSuggestionVerifyOut:
    result, changed = verify_task_suggestions(db, payload.shareurls, account_name=payload.account_name)
    if changed:
        db.commit()
    return TaskSuggestionVerifyOut(**result)


def _bool_is_dir(payload: dict) -> bool:
    if payload.get("is_dir") is not None:
        return bool(payload.get("is_dir"))
    if payload.get("isdir") is not None:
        return str(payload.get("isdir")) in ("1", "true", "True")
    if payload.get("dir") is not None:
        return bool(payload.get("dir"))
    if payload.get("kind") in ("folder", "dir", "directory"):
        return True
    if payload.get("kind") in ("file",):
        return False
    if payload.get("type") in ("folder", "dir"):
        return True
    if payload.get("type") in ("file",):
        return False
    if payload.get("file_type") is not None:
        value = str(payload.get("file_type"))
        if value in ("0", "dir", "folder"):
            return True
        if value in ("1", "file"):
            return False
    return False


def _pick_name(payload: dict) -> str:
    return str(
        payload.get("file_name")
        or payload.get("server_filename")
        or payload.get("fileName")
        or payload.get("name")
        or payload.get("title")
        or payload.get("fid")
        or payload.get("fs_id")
        or ""
    )


def _pick_fid(payload: dict) -> str:
    return str(payload.get("fid") or payload.get("fs_id") or payload.get("file_id") or payload.get("id") or payload.get("fileId") or "")


def _pick_fid_token(payload: dict) -> str | None:
    value = payload.get("fid_token") or payload.get("share_fid_token") or payload.get("token")
    if value is None:
        return None
    return str(value)


def _pick_updated_at(payload: dict):
    return payload.get("updated_at") or payload.get("update_time") or payload.get("mtime") or payload.get("modified_at")


def _pick_size(payload: dict) -> int | None:
    if payload.get("size") is None:
        return None
    try:
        return int(payload.get("size"))
    except (TypeError, ValueError) as exc:
        logger.debug("_pick_size parse failed: %s", exc)
        return None


def _pick_children_count(payload: dict) -> int | None:
    if payload.get("include_items") is not None:
        try:
            return int(payload.get("include_items"))
        except (TypeError, ValueError) as exc:
            logger.debug("_pick_children_count include_items parse failed: %s", exc)
    for key in ("children_count", "child_count", "child_cnt", "count", "cnt", "total"):
        if payload.get(key) is not None:
            try:
                return int(payload.get(key))
            except (TypeError, ValueError) as exc:
                logger.debug("_pick_children_count key=%s parse failed: %s", key, exc)
    file_count = None
    dir_count = None
    for key in ("file_count", "file_cnt", "files", "fileCount", "fileCnt", "sub_file_cnt", "subFileCount"):
        if payload.get(key) is not None:
            try:
                file_count = int(payload.get(key))
                break
            except (TypeError, ValueError) as exc:
                logger.debug("_pick_children_count file_count key=%s parse failed: %s", key, exc)
    for key in ("dir_count", "dir_cnt", "dirs", "dirCount", "dirCnt", "sub_dir_cnt", "subDirCount"):
        if payload.get(key) is not None:
            try:
                dir_count = int(payload.get(key))
                break
            except (TypeError, ValueError) as exc:
                logger.debug("_pick_children_count dir_count key=%s parse failed: %s", key, exc)
    if file_count is None and dir_count is None:
        return None
    return int((file_count or 0) + (dir_count or 0))


@router.get('', response_model=list[TaskOut], dependencies=[Depends(require_permissions(TASK_READ))])
def get_tasks(
    page: int | None = Query(default=None, ge=1),
    page_size: int | None = Query(default=None, ge=1, le=200),
    q: str | None = None,
    enabled: bool | None = None,
    executions_limit: int = Query(default=3, ge=0, le=20),
    db: Session = Depends(get_db),
):
    items = list_tasks_recent_executions(
        db,
        limit=executions_limit,
        page=page,
        page_size=page_size,
        q=q,
        enabled=enabled,
    )
    tmdb_status_map = _load_tmdb_status_map(db, items)
    tmdb_payload_map = _load_tmdb_payload_map(db, items)
    snapshot_map = _load_savepath_snapshot_map(db, items)
    sync_task_uids_map = _load_sync_task_uids_map(db, items)
    library_eps_map = _load_library_eps_map(db, items, tmdb_payload_map)
    return [
        _task_out(
            db,
            item,
            tmdb_status_map=tmdb_status_map,
            tmdb_payload_map=tmdb_payload_map,
            snapshot_map=snapshot_map,
            sync_task_uids_map=sync_task_uids_map,
            library_eps_map=library_eps_map,
        )
        for item in items
    ]


@router.post('/run-all', dependencies=[Depends(require_permissions(TASK_RUN))])
def post_run_all_drama_tasks(
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """顺序执行全部已启用的追剧任务（与前端 runAllDramaTasks 对齐）。"""
    from app.extensions.runtime.task_executor import TaskExecutor

    tasks = (
        db.execute(select(Task).where(Task.task_type == "drama", Task.enabled.is_(True)).order_by(Task.id.asc()))
        .scalars()
        .all()
    )
    ok_cnt = fail_cnt = skipped_cnt = 0
    results: list[dict[str, object]] = []
    for task in tasks:
        try:
            exe = TaskExecutor(db=None).run_task(
                task,
                persist_execution=True,
                repair_banned_after=True,
                audit_enabled=True,
                audit_actor=audit.user_actor(current.user.id, current.user.username),
                audit_source=audit.SOURCE_MANUAL,
                audit_ip=request.client.host if request.client else None,
            )
            st = str(getattr(exe, "status", "") or "failed")
            task_deleted = False
            if st == "success":
                ok_cnt += 1
                try:
                    from app.services.drama_update_progress import maybe_auto_delete_completed_drama_task

                    with SessionLocal() as ddb:
                        del_ok, _del_reason = maybe_auto_delete_completed_drama_task(
                            ddb,
                            int(task.id),
                            execution=exe,
                            trigger="run_all",
                        )
                        if del_ok:
                            ddb.commit()
                            task_deleted = True
                except Exception as del_exc:
                    logger.warning("批量运行后检查完结自动删除失败 task_id=%s err=%s", task.id, del_exc)
            elif st == "skipped":
                skipped_cnt += 1
            else:
                fail_cnt += 1
            results.append(
                {
                    "task_id": task.id,
                    "taskname": task.taskname,
                    "status": st,
                    "message": getattr(exe, "message", None),
                    "task_deleted": task_deleted,
                }
            )
        except Exception as exc:
            fail_cnt += 1
            results.append({"task_id": task.id, "taskname": task.taskname, "status": "failed", "message": str(exc)})

    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="task.run_all",
        target_type="task",
        target_id="*",
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        success=(fail_cnt == 0),
        detail=f"total={len(tasks)} ok={ok_cnt} skipped={skipped_cnt} failed={fail_cnt}",
    )
    db.commit()
    return {
        "ok": fail_cnt == 0,
        "total": len(tasks),
        "success": ok_cnt,
        "skipped": skipped_cnt,
        "failed": fail_cnt,
        "results": results,
    }


@router.post('/run-all/stream', dependencies=[Depends(require_permissions_scoped(TASK_RUN))])
def post_run_all_drama_tasks_stream(
    request: Request,
    current: CurrentUser = Depends(get_current_user_scoped),
):
    """流式顺序执行全部已启用的追剧任务（SSE 输出进度与日志）。"""
    actor_user_id = int(getattr(current.user, "id", 0) or 0)
    actor_username = str(getattr(current.user, "username", "") or "") or None
    audit_ip = request.client.host if request.client else None

    init_payload = {
        "task_id": 0,
        "taskname": "执行全部追剧任务",
        "started_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "preview": False,
    }

    q: queue.Queue[tuple[str, object]] = queue.Queue()
    done_sentinel = object()

    def emit_line(line: str) -> None:
        q.put(("log", line))

    def emit_stage(stage: str) -> None:
        q.put(("stage", stage))

    def worker() -> None:
        log = ExecutionLog(emit_line=emit_line, emit_stage=emit_stage)
        try:
            from app.extensions.runtime.task_executor import TaskExecutor

            with SessionLocal() as wdb:
                tasks = (
                    wdb.execute(select(Task).where(Task.task_type == "drama", Task.enabled.is_(True)).order_by(Task.id.asc()))
                    .scalars()
                    .all()
                )
                task_ids = [(int(t.id), str(t.taskname or f"任务 #{t.id}")) for t in tasks]

            total = len(task_ids)
            if total == 0:
                log.line("没有已启用的追剧任务可执行")
                q.put(
                    (
                        "done",
                        {
                            "status": "success",
                            "message": "没有已启用的追剧任务",
                            "execution": {
                                "id": 0,
                                "task_id": 0,
                                "status": "success",
                                "started_at": log.started_at.isoformat(),
                                "finished_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                                "message": "没有已启用的追剧任务",
                                "stage": "完成",
                                "run_log": log.render(),
                            },
                        },
                    )
                )
                return

            ok_cnt = fail_cnt = skipped_cnt = 0
            for idx, (tid, tname) in enumerate(task_ids, start=1):
                emit_stage(f"执行 {idx}/{total}：{tname}")
                log.section(f"[{idx}/{total}] {tname}")
                try:
                    with SessionLocal() as tdb:
                        task_row = tdb.get(Task, tid)
                        if task_row is None:
                            skipped_cnt += 1
                            log.line("任务已不存在，跳过")
                            continue
                        exe = TaskExecutor(db=None).run_task(
                            task_row,
                            log=log,
                            persist_execution=True,
                            repair_banned_after=True,
                            audit_enabled=True,
                            audit_actor=audit.user_actor(actor_user_id, actor_username),
                            audit_source=audit.SOURCE_MANUAL,
                            audit_ip=audit_ip,
                        )
                        st = str(getattr(exe, "status", "") or "failed")
                        if st == "success":
                            ok_cnt += 1
                            try:
                                from app.services.drama_update_progress import maybe_auto_delete_completed_drama_task

                                del_ok, del_reason = maybe_auto_delete_completed_drama_task(
                                    tdb,
                                    int(tid),
                                    execution=exe,
                                    trigger="run_all_stream",
                                )
                                if del_ok:
                                    tdb.commit()
                                    log.line(f"订阅已完成（{del_reason}），已按开关自动删除该追剧任务（保留网盘文件与 STRM）")
                            except Exception as del_exc:
                                logger.warning("流式批量运行后检查完结自动删除失败 task_id=%s err=%s", tid, del_exc)
                        elif st == "skipped":
                            skipped_cnt += 1
                        else:
                            fail_cnt += 1
                except Exception as exc:
                    fail_cnt += 1
                    log.line(f"任务执行异常：{exc}")

            summary = f"全部执行完成：共 {total} 个（成功 {ok_cnt} / 跳过 {skipped_cnt} / 失败 {fail_cnt}）"
            log.section("汇总")
            log.line(summary)
            final_status = "success" if fail_cnt == 0 else ("partial" if (ok_cnt + skipped_cnt) > 0 else "failed")
            q.put(
                (
                    "done",
                    {
                        "status": final_status,
                        "message": summary,
                        "execution": {
                            "id": 0,
                            "task_id": 0,
                            "status": final_status,
                            "started_at": log.started_at.isoformat(),
                            "finished_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                            "message": summary,
                            "stage": "完成",
                            "run_log": log.render(),
                        },
                    },
                )
            )
        except Exception as exc:
            msg = str(exc) or type(exc).__name__
            log.line(f"批量执行异常：{msg}")
            q.put(("done", {"status": "failed", "message": msg}))
        finally:
            q.put(("done_sentinel", done_sentinel))

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()

    def sse(event: str, data: object) -> bytes:
        return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8")

    def gen():
        yield sse("init", init_payload)
        while True:
            try:
                kind, value = q.get(timeout=15)
            except queue.Empty:
                yield b": ping\n\n"
                continue
            if kind == "log":
                yield sse("log", {"line": value})
            elif kind == "stage":
                yield sse("stage", {"stage": value})
            elif kind == "done":
                yield sse("done", value)
            elif kind == "done_sentinel":
                break

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/drama/stop-completed", response_model=StopCompletedDramaTasksOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_stop_completed_drama_tasks(request: Request, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    language, poster_language = _tmdb_lang_pair(db)

    checked = (
        db.execute(
            select(func.count(Task.id)).where(
                Task.task_type == "drama",
                Task.enabled.is_(True),
                Task.tmdb_id.is_not(None),
                Task.tmdb_media_type.in_(["tv", "movie"]),
            )
        )
        .scalar_one()
    )
    ended_tv_statuses = ["Ended", "Canceled"]
    ended_movie_statuses = ["Released"]
    matched_ids = (
        db.execute(
            select(Task.id)
            .join(
                TMDBMediaCache,
                and_(
                    TMDBMediaCache.media_type == Task.tmdb_media_type,
                    TMDBMediaCache.tmdb_id == Task.tmdb_id,
                    TMDBMediaCache.language == language,
                    TMDBMediaCache.poster_language == poster_language,
                ),
            )
            .where(
                Task.task_type == "drama",
                Task.enabled.is_(True),
                Task.tmdb_id.is_not(None),
                or_(
                    and_(Task.tmdb_media_type == "tv", TMDBMediaCache.status.in_(ended_tv_statuses)),
                    and_(Task.tmdb_media_type == "movie", TMDBMediaCache.status.in_(ended_movie_statuses)),
                ),
            )
            .order_by(Task.id.desc())
        )
        .scalars()
        .all()
    )

    stopped = 0
    deleted = 0
    eligible_ids: list[int] = []
    if matched_ids:
        from app.services.drama_update_progress import (
            evaluate_drama_task_completed,
            maybe_auto_delete_completed_drama_task,
        )

        # v2.37.7: 严格收紧「停止已完结」口径——仅停止/删除真正已完成转存（电影已转存、剧集已完结且追平）的任务，
        # 绝不误停仍在等待自动搜源或尚未转存成功的任务（如零链接待搜源电影）
        remaining_to_stop: list[int] = []
        for mid in matched_ids:
            task_obj = db.get(Task, int(mid))
            if task_obj is None:
                continue
            completed, _reason = evaluate_drama_task_completed(db, task_obj, execution=None)
            if not completed:
                continue
            eligible_ids.append(int(mid))
            del_ok, _del_reason = maybe_auto_delete_completed_drama_task(
                db,
                int(mid),
                execution=None,
                trigger="stop_completed",
            )
            if del_ok:
                deleted += 1
            else:
                remaining_to_stop.append(int(mid))
        if remaining_to_stop:
            db.execute(sa_update(Task).where(Task.id.in_(remaining_to_stop)).values(enabled=False))
            stopped = len(remaining_to_stop)

    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="task.drama.stop_completed",
        target_type="task",
        target_id="drama",
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        success=True,
        detail=f"checked={checked}, matched={len(eligible_ids)}, stopped={stopped}, deleted={deleted}",
    )
    db.commit()

    return StopCompletedDramaTasksOut(
        checked=int(checked or 0),
        matched=len(eligible_ids),
        stopped=stopped,
        deleted=deleted,
        task_ids=eligible_ids[:50],
    )


@router.post("/drama/savepath-snapshots/sync", response_model=SavepathSnapshotSyncOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_sync_drama_savepath_snapshots(
    request: Request, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)
):
    items = (
        db.execute(select(Task).where(Task.task_type == "drama").order_by(Task.id.desc()))
        .scalars()
        .all()
    )
    checked = len(items)
    if not items:
        return SavepathSnapshotSyncOut(checked=0, synced=0, skipped=0, failed=0, items=[])

    manager = DatabaseAccountManager(db)
    task_payloads = [{"shareurl": str(t.shareurl or ""), "account_name": getattr(t, "account_name", None)} for t in items]
    manager.init_for_tasks(task_payloads)

    synced = 0
    skipped = 0
    failed = 0
    out_items: list[SavepathSnapshotSyncItemOut] = []
    for task in items:
        ok = False
        msg = None
        try:
            payload = {"shareurl": str(task.shareurl or ""), "account_name": getattr(task, "account_name", None)}
            adapter = manager.get_adapter_for_task(payload)
            if adapter is None:
                msg = "没有可用的驱动账号"
                failed += 1
            else:
                if not getattr(adapter, "is_active", False):
                    adapter.init()
                from app.services.task_savepath_snapshot import capture_and_upsert_snapshot

                account_name = str(getattr(adapter, "account_name", "") or getattr(task, "account_name", "") or "").strip()
                row = capture_and_upsert_snapshot(
                    db,
                    task_uid=str(getattr(task, "task_uid", "") or "").strip(),
                    savepath=str(getattr(task, "savepath", "") or "").strip(),
                    adapter=adapter,
                    account_name=account_name,
                    emit_line=None,
                )
                if row is None:
                    msg = "快照生成失败"
                    skipped += 1
                else:
                    ok = True
                    synced += 1
        except Exception as e:
            msg = str(e) or type(e).__name__
            failed += 1

        if len(out_items) < 50:
            out_items.append(
                SavepathSnapshotSyncItemOut(
                    task_id=int(getattr(task, "id", 0) or 0),
                    task_uid=str(getattr(task, "task_uid", "") or ""),
                    taskname=str(getattr(task, "taskname", "") or ""),
                    ok=ok,
                    message=msg,
                )
            )

    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="task.drama.sync_savepath_snapshots",
        target_type="task",
        target_id="drama",
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        success=True,
        detail=f"checked={checked}, synced={synced}, skipped={skipped}, failed={failed}",
    )
    db.commit()
    return SavepathSnapshotSyncOut(checked=checked, synced=synced, skipped=skipped, failed=failed, items=out_items)


@router.post('', response_model=TaskOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_task(request: Request, payload: TaskCreateIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    task = create_task(db, **payload.model_dump())
    audit.write_audit_log(db, actor_user_id=current.user.id, action='task.create', target_type='task', target_id=str(task.id), ip=request.client.host if request.client else None, user_agent=request.headers.get('user-agent'), success=True)
    db.commit()
    db.refresh(task)
    # F-073: 零链接追剧任务创建后立即后台异步自动搜源并回填
    if str(getattr(task, "task_type", "") or "") == "drama" and not str(getattr(task, "shareurl", "") or "").strip():
        from app.services.drama_share_autoupdate import trigger_async_auto_search_for_task

        trigger_async_auto_search_for_task(int(task.id), action="initial_backfill", trigger="auto", task_name=task.taskname)
    return _task_out(db, task)


class TaskAutoSearchIn(BaseModel):
    confirm: bool = False


@router.post('/{task_id:int}/auto-search', status_code=202, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_task_auto_search(
    request: Request,
    task_id: int,
    payload: TaskAutoSearchIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """F-064 / F-073 / R2-80 / R2-85: 异步触发指定追剧任务的全网盘自动搜源并立即返回 202，必须显式 confirm=true。"""
    from app.services.drama_share_autoupdate import trigger_async_auto_search_for_task

    if payload is None or not bool(payload.confirm):
        raise bad_request("AUTO_SEARCH_CONFIRM_REQUIRED", "触发自动搜源必须显式传入 confirm=true")
    task = get_task(db, task_id)
    res = trigger_async_auto_search_for_task(
        int(task.id),
        action="manual_search",
        trigger="manual",
        task_name=task.taskname,
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action='task.auto_search',
        target_type='task',
        target_id=str(task_id),
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get('user-agent'),
        success=True,
        detail=f"queued={bool(res.get('queued'))} already_running={bool(res.get('already_running'))}",
    )
    db.commit()
    return res


@router.post('/{task_id:int}/plan-transfer', dependencies=[Depends(require_permissions(TASK_READ))])
def post_task_plan_transfer(
    task_id: int,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """F-087: 订阅/追剧任务只读转存预演（不落盘、不建目录，返回拟转存清单、总大小与判重跳过统计）。"""
    from app.services.task_transfer_plan import plan_drama_task_transfer

    task = get_task(db, task_id)
    return plan_drama_task_transfer(db, task)


@router.patch('/{task_id:int}', response_model=TaskOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def patch_task(request: Request, task_id: int, payload: TaskUpdateIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    task = update_task(db, task_id, **payload.model_dump(exclude_unset=True))
    audit.write_audit_log(db, actor_user_id=current.user.id, action='task.update', target_type='task', target_id=str(task_id), ip=request.client.host if request.client else None, user_agent=request.headers.get('user-agent'), success=True)
    db.commit()
    db.refresh(task)
    return _task_out(db, task)


@router.patch('/{task_id:int}/status', response_model=TaskOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def patch_task_status(request: Request, task_id: int, payload: TaskStatusIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    task = set_task_enabled(db, task_id, payload.enabled)
    audit.write_audit_log(db, actor_user_id=current.user.id, action='task.status', target_type='task', target_id=str(task_id), ip=request.client.host if request.client else None, user_agent=request.headers.get('user-agent'), success=True, detail=f'enabled={payload.enabled}')
    db.commit()
    db.refresh(task)
    return _task_out(db, task)


@router.delete('/{task_id:int}', dependencies=[Depends(require_permissions(TASK_WRITE))])
def delete_task_by_id(request: Request, task_id: int, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    delete_task(db, task_id)
    audit.write_audit_log(db, actor_user_id=current.user.id, action='task.delete', target_type='task', target_id=str(task_id), ip=request.client.host if request.client else None, user_agent=request.headers.get('user-agent'), success=True)
    db.commit()
    return {'ok': True}


@router.post('/{task_id:int}/clone', response_model=TaskOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_clone_task(request: Request, task_id: int, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    """v2.9.0: 一键克隆任务（默认停用并带「- 副本」后缀，跳过 shareurl 防重拦截）。"""
    orig = get_task(db, task_id)
    orig_extra = json.loads(orig.extra_json) if orig.extra_json else {}
    orig_addition = json.loads(orig.addition_json) if orig.addition_json else {}
    share_links = [x["url"] for x in load_share_links(orig) if x.get("url")]
    cloned = create_task(
        db,
        task_type=orig.task_type,
        taskname=f"{orig.taskname} - 副本",
        shareurl=orig.shareurl,
        shareurls=share_links or None,
        savepath=orig.savepath,
        pattern=orig.pattern,
        replace=orig.replace,
        enddate=orig.enddate,
        ignore_extension=bool(orig.ignore_extension),
        sort_index=orig.sort_index,
        startfid=None,
        account_name=orig.account_name,
        update_subdir=orig.update_subdir,
        tmdb_id=orig.tmdb_id,
        tmdb_media_type=orig.tmdb_media_type,
        enabled=False,
        addition=orig_addition,
        extra=orig_extra,
        force=True,
    )
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action='task.clone',
        target_type='task',
        target_id=str(cloned.id),
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get('user-agent'),
        success=True,
        detail=f'cloned_from={orig.id}',
    )
    db.commit()
    db.refresh(cloned)
    return _task_out(db, cloned)


@router.post('/{task_id:int}/run', response_model=TaskExecutionOut, dependencies=[Depends(require_permissions(TASK_RUN))])
def post_run_task(request: Request, task_id: int, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    task = get_task(db, task_id)
    db.close()
    keep_tree = str(getattr(task, "task_type", "") or "") == "drama"
    execution = TaskExecutor(db).run_task(
        task,
        keep_runtime_tree=keep_tree,
        repair_banned_after=True,
        audit_actor=current.user,
        audit_source=audit.SOURCE_MANUAL,
        audit_ip=request.client.host if request.client else None,
    )
    with SessionLocal() as adb:
        if str(getattr(task, "task_type", "") or "") == "drama":
            try:
                section, should_notify = build_task_section(task, execution)
                if should_notify:
                    ex_status = str(getattr(execution, "status", "") or "success").lower()
                    ev_key = "task_done" if ex_status == "success" else "task_partial"
                    send_runtime(
                        adb,
                        DRAMA_NOTIFY_TITLE,
                        section,
                        event_key=ev_key,
                        ctx={
                            "task_name": str(getattr(task, "taskname", "") or ""),
                            "count": int(getattr(execution, "saved_count", 0) or 0),
                            "status": ex_status,
                            "reason": section,
                            "account": str(getattr(task, "account_name", "") or ""),
                        },
                    )
            except Exception as notify_exc:
                logger.debug("manual task run notify skipped: %s", notify_exc)
        adb.commit()
    linked_started = False
    if str(getattr(task, "task_type", "") or "") == "drama" and should_trigger_linked_sync_for_drama_execution(execution):
        drama_uid = str(getattr(task, "task_uid", "") or "").strip()
        account_name = str(getattr(task, "account_name", "") or "").strip() or str(
            getattr(getattr(execution, "_runtime_adapter", None), "account_name", "") or ""
        ).strip()
        savepath = str(getattr(task, "savepath", "") or "").strip() or str(
            (getattr(execution, "_runtime_task_data", None) or {}).get("savepath") or ""
        ).strip()
        tree = getattr(execution, "_runtime_tree", None)
        changed_dirs = getattr(tree, "_changed_relative_dirs", None) if tree is not None else None
        changed_relative_dirs = changed_dirs if isinstance(changed_dirs, list) else []
        with SessionLocal() as tdb:
            account_id = (
                tdb.execute(select(DriveAccount.id).where(DriveAccount.name == account_name)).scalars().first()
                if account_name
                else None
            )
        if drama_uid and account_id and savepath:
            linked_started = True
            tid_for_auto_del = int(getattr(task, "id", 0) or 0)

            def _linked_worker() -> None:
                log = ExecutionLog()
                try:
                    result = run_drama_linked_pipeline(
                        drama_task_uid=drama_uid,
                        drama_task_id=tid_for_auto_del or None,
                        drama_account_id=int(account_id),
                        drama_savepath=savepath,
                        changed_relative_dirs=changed_relative_dirs,
                        source="api.tasks.run",
                        log=log,
                    )
                    summary_lines = [
                        "追剧联动后置流程完成",
                        f"drama_uid={drama_uid}",
                        f"sync_tasks={len(result.get('sync_results') or [])}",
                        f"cas_tasks={len(result.get('cas_tasks') or [])}",
                        f"strm_ok={bool((result.get('strm') or {}).get('ok'))}",
                    ]
                    with SessionLocal() as ndb:
                        send_runtime(ndb, DRAMA_NOTIFY_TITLE, "\n".join(summary_lines))
                        ndb.commit()
                    if tid_for_auto_del > 0:
                        from app.services.drama_update_progress import maybe_auto_delete_completed_drama_task

                        with SessionLocal() as ddb:
                            del_ok, _del_reason = maybe_auto_delete_completed_drama_task(
                                ddb,
                                tid_for_auto_del,
                                execution=execution,
                                trigger="manual_run",
                            )
                            if del_ok:
                                ddb.commit()
                except Exception as exc:
                    message = str(getattr(exc, "message", None) or str(exc) or type(exc).__name__).strip()
                    with SessionLocal() as ndb:
                        send_runtime(ndb, DRAMA_NOTIFY_TITLE, f"追剧联动后置流程失败 drama_uid={drama_uid}\nerr={message}")
                        ndb.commit()

            threading.Thread(target=_linked_worker, daemon=True).start()
    if (not linked_started) and str(getattr(task, "task_type", "") or "") == "drama":
        try:
            from app.services.drama_update_progress import maybe_auto_delete_completed_drama_task

            with SessionLocal() as ddb:
                del_ok, _del_reason = maybe_auto_delete_completed_drama_task(
                    ddb,
                    int(getattr(task, "id", 0) or 0),
                    execution=execution,
                    trigger="manual_run",
                )
                if del_ok:
                    ddb.commit()
        except Exception as del_exc:
            logger.warning("手动运行后检查完结自动删除失败 task_id=%s err=%s", task_id, del_exc)
    return _execution_out(execution)


@router.post('/{task_id:int}/run/stream', dependencies=[Depends(require_permissions_scoped(TASK_RUN))])
def post_run_task_stream(request: Request, task_id: int, current: CurrentUser = Depends(get_current_user_scoped)):
    actor_user_id = int(getattr(current.user, "id", 0) or 0)
    actor_username = str(getattr(current.user, "username", "") or "") or None
    audit_ip = request.client.host if request.client else None
    with SessionLocal() as adb:
        task = get_task(adb, task_id)
        init_payload = {
            "task_id": int(task.id),
            "taskname": str(task.taskname),
            "started_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }

    q: queue.Queue[tuple[str, object]] = queue.Queue()
    done_sentinel = object()

    def emit_line(line: str) -> None:
        q.put(("log", line))

    def emit_stage(stage: str) -> None:
        q.put(("stage", stage))

    def worker() -> None:
        log = ExecutionLog(emit_line=emit_line, emit_stage=emit_stage)
        try:
            with SessionLocal() as wdb:
                wtask = get_task(wdb, task_id)
            keep_tree = str(getattr(wtask, "task_type", "") or "") == "drama"
            execution = TaskExecutor(db=None).run_task(
                wtask,
                log=log,
                keep_runtime_tree=keep_tree,
                repair_banned_after=True,
                audit_actor=audit.user_actor(actor_user_id, actor_username),
                audit_source=audit.SOURCE_MANUAL,
                audit_ip=audit_ip,
            )
            snapshot_row_id = int(getattr(execution, "_snapshot_row_id", 0) or 0) or None
            if snapshot_row_id and int(getattr(execution, "id", 0) or 0) > 0:
                try:
                    TaskExecutor(db=None)._attach_snapshot_execution(
                        snapshot_id=snapshot_row_id,
                        execution_id=int(getattr(execution, "id", 0) or 0),
                    )
                except Exception as exc:
                    logger.warning(
                        "快照执行关联回填失败 task_id=%s execution_id=%s snapshot_id=%s err=%s",
                        task_id,
                        int(getattr(execution, "id", 0) or 0),
                        snapshot_row_id,
                        str(exc).strip() or type(exc).__name__,
                    )
            if str(getattr(wtask, "task_type", "") or "") == "drama":
                with SessionLocal() as ndb:
                    try:
                        section, should_notify = build_task_section(wtask, execution)
                        if should_notify:
                            send_runtime(ndb, DRAMA_NOTIFY_TITLE, section)
                            ndb.commit()
                    except Exception:
                        ndb.rollback()
                tree_sum = str(getattr(execution, "tree_summary", "") or "")
                logger.info(
                    "追剧任务流式执行完成，准备同步判定: execution.status=%s tree_summary=%s",
                    str(getattr(execution, "status", "") or ""),
                    tree_sum[:100],
                )
                if should_trigger_linked_sync_for_drama_execution(execution):
                    uid = str(getattr(wtask, "task_uid", "") or "").strip()
                    logger.info("追剧同步判定为 True，准备执行联动后置流程 uid=%s", uid)
                    account_name = str(getattr(wtask, "account_name", "") or "").strip() or str(
                        getattr(getattr(execution, "_runtime_adapter", None), "account_name", "") or ""
                    ).strip()
                    savepath = str(getattr(wtask, "savepath", "") or "").strip() or str(
                        (getattr(execution, "_runtime_task_data", None) or {}).get("savepath") or ""
                    ).strip()
                    tree = getattr(execution, "_runtime_tree", None)
                    changed_dirs = getattr(tree, "_changed_relative_dirs", None) if tree is not None else None
                    changed_relative_dirs = changed_dirs if isinstance(changed_dirs, list) else []
                    with SessionLocal() as tdb:
                        account_id = (
                            tdb.execute(select(DriveAccount.id).where(DriveAccount.name == account_name)).scalars().first()
                            if account_name
                            else None
                        )
                    if uid and account_id and savepath:
                        run_drama_linked_pipeline(
                            drama_task_uid=uid,
                            drama_task_id=int(getattr(wtask, "id", 0) or 0) or None,
                            drama_account_id=int(account_id),
                            drama_savepath=savepath,
                            changed_relative_dirs=changed_relative_dirs,
                            source="api.tasks.run.stream",
                            log=log,
                        )
                else:
                    logger.warning(
                        "追剧同步判定为 False，不触发同步任务 execution.status=%s tree_summary=%s run_log 前100=%s",
                        str(getattr(execution, "status", "") or ""),
                        tree_sum[:100],
                        str(getattr(execution, "run_log", "") or "")[:100],
                    )
            task_deleted = False
            task_deleted_reason = ""
            if str(getattr(wtask, "task_type", "") or "") == "drama":
                try:
                    from app.services.drama_update_progress import maybe_auto_delete_completed_drama_task

                    with SessionLocal() as ddb:
                        del_ok, del_reason = maybe_auto_delete_completed_drama_task(
                            ddb,
                            int(task_id),
                            execution=execution,
                            trigger="manual_stream",
                        )
                        if del_ok:
                            ddb.commit()
                            task_deleted = True
                            task_deleted_reason = del_reason
                            log.section("自动清理")
                            log.line(f"订阅已完成（{del_reason}），已按开关自动删除本追剧任务（保留网盘文件与 STRM）")
                except Exception as del_exc:
                    logger.warning("流式运行后检查完结自动删除失败 task_id=%s err=%s", task_id, del_exc)
            q.put(
                (
                    "done",
                    {
                        "status": execution.status,
                        "message": execution.message,
                        "task_deleted": task_deleted,
                        "task_deleted_reason": task_deleted_reason or None,
                        "execution": _execution_out(execution).model_dump(mode="json"),
                    },
                )
            )
        except Exception as exc:
            message = getattr(exc, "message", None) or str(exc).strip() or type(exc).__name__
            log.section("异常")
            log.line(message)
            q.put(
                (
                    "done",
                    {
                        "status": "failed",
                        "message": message,
                        "execution": {
                            "id": 0,
                            "task_id": task_id,
                            "status": "failed",
                            "started_at": log.started_at.isoformat(),
                            "finished_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                            "tree_summary": None,
                            "message": message,
                            "stage": log.stage,
                            "run_log": log.render(),
                            "adapter_snapshot": {},
                            "plugins_snapshot": [],
                        },
                    },
                )
            )
        finally:
            q.put(("done_sentinel", done_sentinel))

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()

    def sse(event: str, data: object) -> bytes:
        payload = json.dumps(data, ensure_ascii=False)
        return f"event: {event}\ndata: {payload}\n\n".encode("utf-8")

    def gen():
        yield sse("init", init_payload)
        while True:
            try:
                kind, value = q.get(timeout=15)
            except queue.Empty:
                yield b": ping\n\n"
                continue
            if kind == "log":
                yield sse("log", {"line": str(value)})
                continue
            if kind == "stage":
                yield sse("stage", {"stage": str(value)})
                continue
            if kind == "done":
                yield sse("done", value)
                continue
            if kind == "done_sentinel":
                break

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post('/run/stream', dependencies=[Depends(require_permissions_scoped(TASK_RUN))])
def post_run_task_stream_by_payload(request: Request, payload: TaskCreateIn, current: CurrentUser = Depends(get_current_user_scoped)):
    import uuid

    is_run_once = bool(str(payload.task_uid or "").strip())
    actor_user_id = int(getattr(current.user, "id", 0) or 0)
    actor_username = str(getattr(current.user, "username", "") or "") or None
    audit_ip = request.client.host if request.client else None

    init_payload = {
        "task_id": 0,
        "taskname": str(payload.taskname),
        "started_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "preview": True,
    }
    if not is_run_once:
        with SessionLocal() as adb:
            audit.write_audit_log(
                adb,
                actor_user_id=current.user.id,
                action='task.run.preview_stream',
                target_type='task',
                target_id='0',
                ip=audit_ip,
                user_agent=request.headers.get('user-agent'),
                success=True,
                detail=str(payload.taskname or ""),
            )
            adb.commit()

    q: queue.Queue[tuple[str, object]] = queue.Queue()
    done_sentinel = object()

    def emit_line(line: str) -> None:
        q.put(("log", line))

    def emit_stage(stage: str) -> None:
        q.put(("stage", stage))

    def worker() -> None:
        with SessionLocal() as wdb:
            log = ExecutionLog(emit_line=emit_line, emit_stage=emit_stage)
            try:
                task_uid = (str(payload.task_uid or "").strip() or f"preview-{uuid.uuid4().hex}")
                # 带 task_uid 且已存在的任务：用真实任务行（持久化执行记录），以便失败时写封禁+触发自动修复、
                # 成功时触发115自动换链；无 task_uid（新建任务试跑）仍走临时任务不落库
                existing_task_id = 0
                existing_shareurl_list_json: str | None = None
                if str(payload.task_uid or "").strip():
                    row = wdb.execute(select(Task).where(Task.task_uid == task_uid)).scalars().first()
                    existing_task_id = int(getattr(row, "id", 0) or 0)
                    existing_shareurl_list_json = getattr(row, "shareurl_list_json", None) if row is not None else None
                wtask = Task(
                    task_uid=task_uid,
                    task_type=str(payload.task_type or "generic"),
                    taskname=str(payload.taskname or ""),
                    shareurl=str(payload.shareurl or ""),
                    savepath=str(payload.savepath or ""),
                    pattern=(str(payload.pattern) if payload.pattern is not None else None),
                    replace=(str(payload.replace) if payload.replace is not None else None),
                    enddate=(str(payload.enddate) if payload.enddate is not None else None),
                    ignore_extension=bool(payload.ignore_extension),
                    sort_index=(int(payload.sort_index) if payload.sort_index is not None else None),
                    startfid=(str(payload.startfid) if payload.startfid is not None else None),
                    account_name=(str(payload.account_name) if payload.account_name is not None else None),
                    update_subdir=(str(payload.update_subdir) if payload.update_subdir is not None else None),
                    tmdb_id=(int(payload.tmdb_id) if payload.tmdb_id is not None else None),
                    tmdb_media_type=(str(payload.tmdb_media_type) if payload.tmdb_media_type is not None else None),
                    enabled=True,
                    addition_json=json.dumps(payload.addition or {}, ensure_ascii=False),
                    extra_json=json.dumps(payload.extra or {}, ensure_ascii=False),
                )
                # 多源链接来源优先级：payload 显式传入 > 已保存任务的链接列表。
                # 卡片“运行一次”等调用方的 payload 不带 shareurls，必须从库里取，否则会退化为只跑主链接
                payload_shareurls = [str(x or "").strip() for x in (getattr(payload, "shareurls", None) or []) if str(x or "").strip()]
                if payload_shareurls:
                    from app.services.task_share_links import new_link as _new_share_link

                    if not str(wtask.shareurl or "").strip():
                        wtask.shareurl = payload_shareurls[0]
                    wtask.shareurl_list_json = json.dumps(
                        [_new_share_link(u) for u in payload_shareurls], ensure_ascii=False
                    )
                elif existing_shareurl_list_json:
                    wtask.shareurl_list_json = existing_shareurl_list_json
                wtask.id = existing_task_id
                wdb.close()
                execution = TaskExecutor(db=None).run_task(
                    wtask,
                    log=log,
                    persist_execution=bool(existing_task_id > 0),
                    repair_banned_after=bool(existing_task_id > 0),
                    # 运行一次记 task.run 审计（以意图为准，即使任务行已不存在也留痕）；纯预览不记，避免试跑刷屏
                    audit_enabled=is_run_once,
                    audit_actor=audit.user_actor(actor_user_id, actor_username),
                    audit_source=audit.SOURCE_MANUAL,
                    audit_ip=audit_ip,
                )
                if str(getattr(wtask, "task_type", "") or "") == "drama":
                    if should_trigger_linked_sync_for_drama_execution(execution):
                        drama_uid = str(getattr(wtask, "task_uid", "") or "").strip()
                        account_name = str(getattr(wtask, "account_name", "") or "").strip() or str(
                            getattr(getattr(execution, "_runtime_adapter", None), "account_name", "") or ""
                        ).strip()
                        savepath = str(getattr(wtask, "savepath", "") or "").strip() or str(
                            (getattr(execution, "_runtime_task_data", None) or {}).get("savepath") or ""
                        ).strip()
                        tree = getattr(execution, "_runtime_tree", None)
                        changed_dirs = getattr(tree, "_changed_relative_dirs", None) if tree is not None else None
                        changed_relative_dirs = changed_dirs if isinstance(changed_dirs, list) else []
                        with SessionLocal() as tdb:
                            account_id = (
                                tdb.execute(select(DriveAccount.id).where(DriveAccount.name == account_name)).scalars().first()
                                if account_name
                                else None
                            )
                        if drama_uid and account_id and savepath:
                            payload_sync_uids = [str(u) for u in (getattr(payload, "sync_task_uids", None) or []) if str(u or "").strip()]
                            run_drama_linked_pipeline(
                                drama_task_uid=drama_uid,
                                drama_task_id=int(getattr(wtask, "id", 0) or 0) or None,
                                drama_account_id=int(account_id),
                                drama_savepath=savepath,
                                changed_relative_dirs=changed_relative_dirs,
                                source="api.tasks.run.stream.preview",
                                log=log,
                                sync_task_uids=payload_sync_uids or None,
                            )
                        else:
                            # Fallback: trigger sync tasks from payload if full pipeline cannot run
                            payload_sync_uids = getattr(payload, "sync_task_uids", None) or []
                            if payload_sync_uids:
                                trigger_sync_tasks_by_sync_uids(list(payload_sync_uids), source="api.tasks.run.stream.preview")
                task_deleted = False
                task_deleted_reason = ""
                if existing_task_id > 0 and str(getattr(wtask, "task_type", "") or "") == "drama":
                    try:
                        from app.services.drama_update_progress import maybe_auto_delete_completed_drama_task

                        with SessionLocal() as ddb:
                            del_ok, del_reason = maybe_auto_delete_completed_drama_task(
                                ddb,
                                int(existing_task_id),
                                execution=execution,
                                trigger="manual_run_stream",
                            )
                            if del_ok:
                                ddb.commit()
                                task_deleted = True
                                task_deleted_reason = del_reason
                                log.section("自动清理")
                                log.line(f"订阅已完成（{del_reason}），已按开关自动删除本追剧任务（保留网盘文件与 STRM）")
                    except Exception as del_exc:
                        logger.warning("卡片流式运行后检查完结自动删除失败 task_id=%s err=%s", existing_task_id, del_exc)
                q.put(
                    (
                        "done",
                        {
                            "status": execution.status,
                            "message": execution.message,
                            "task_deleted": task_deleted,
                            "task_deleted_reason": task_deleted_reason or None,
                            "execution": _execution_out(execution).model_dump(mode="json"),
                        },
                    )
                )
            except Exception as exc:
                wdb.rollback()
                message = getattr(exc, "message", None) or str(exc).strip() or type(exc).__name__
                log.section("异常")
                log.line(message)
                q.put(
                    (
                        "done",
                        {
                            "status": "failed",
                            "message": message,
                            "execution": {
                                "id": 0,
                                "task_id": 0,
                                "status": "failed",
                                "started_at": log.started_at.isoformat(),
                                "finished_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                                "tree_summary": None,
                                "message": message,
                                "stage": log.stage,
                                "run_log": log.render(),
                                "adapter_snapshot": {},
                                "plugins_snapshot": [],
                            },
                        },
                    )
                )
            finally:
                q.put(("done_sentinel", done_sentinel))

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()

    def sse(event: str, data: object) -> bytes:
        payload_s = json.dumps(data, ensure_ascii=False)
        return f"event: {event}\ndata: {payload_s}\n\n".encode("utf-8")

    def gen():
        yield sse("init", init_payload)
        while True:
            try:
                kind, value = q.get(timeout=15)
            except queue.Empty:
                yield b": ping\n\n"
                continue
            if kind == "log":
                yield sse("log", {"line": str(value)})
                continue
            if kind == "stage":
                yield sse("stage", {"stage": str(value)})
                continue
            if kind == "done":
                yield sse("done", value)
                continue
            if kind == "done_sentinel":
                break

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get('/scheduler', response_model=TaskSchedulerSettingOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_task_scheduler_setting(db: Session = Depends(get_db)):
    setting = get_or_create_task_scheduler_setting(db)
    db.commit()
    db.refresh(setting)
    return _scheduler_out(setting)


@router.patch('/scheduler', response_model=TaskSchedulerSettingOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def patch_task_scheduler_setting(request: Request, payload: TaskSchedulerSettingUpdateIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    setting = update_task_scheduler_setting(db, **payload.model_dump(exclude_unset=True))
    audit.write_audit_log(db, actor_user_id=current.user.id, action='task.scheduler.update', target_type='task_scheduler_setting', target_id=str(setting.id), ip=request.client.host if request.client else None, user_agent=request.headers.get('user-agent'), success=True)
    db.commit()
    db.refresh(setting)
    task_scheduler_manager.reload()
    return _scheduler_out(setting)


@router.post("/repair-banned", response_model=RepairBannedTasksOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_repair_banned_tasks(db: Session = Depends(get_db)) -> RepairBannedTasksOut:
    result = repair_banned_drama_tasks(db)
    return RepairBannedTasksOut(**(result or {}))


@router.post('/{task_id:int}/shareurls/check', response_model=TaskShareUrlsCheckOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_check_task_shareurls(
    request: Request,
    task_id: int,
    payload: TaskShareUrlsCheckIn | None = None,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    task = get_task(db, task_id)
    results = check_task_share_links(db, task, shareurls=(payload.shareurls if payload is not None else None))
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action='task.shareurls_check',
        target_type='task',
        target_id=str(task_id),
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get('user-agent'),
        success=True,
        detail=f"checked={len(results)}, valid={sum(1 for x in results if x['ok'])}",
    )
    db.commit()
    return TaskShareUrlsCheckOut(items=[TaskShareUrlsCheckItemOut(**x) for x in results])


@router.post('/{task_id:int}/shareurls/activate', response_model=TaskOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_activate_task_shareurl(request: Request, task_id: int, payload: TaskShareUrlActivateIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    task = get_task(db, task_id)
    url = str(payload.shareurl or "").strip()
    known = {x["url"] for x in load_share_links(task)}
    if url not in known:
        raise bad_request('TASK_SHAREURL_NOT_IN_LIST', '指定链接不在任务的分享链接列表中')
    promote_link(db, task_id, url)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action='task.shareurl_switch',
        target_type='task',
        target_id=str(task_id),
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get('user-agent'),
        success=True,
        detail=f"手动切换主链接：{url}",
    )
    db.commit()
    db.refresh(task)
    return _task_out(db, task)


@router.post('/{task_id:int}/shareurl/rollback', response_model=TaskOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_rollback_task_shareurl(
    request: Request,
    task_id: int,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """T4 (R2-111): 一键回滚任务主链接至上次换链前的旧主链（优先读取 extra.auto_search.last_switch_diff.old.shareurl）。"""
    from datetime import datetime, timezone
    from app.services import operation_logs
    from app.services.task_share_links import replace_active_link

    task = get_task(db, task_id)
    current_url = str(getattr(task, "shareurl", "") or "").strip()
    extra = json.loads(task.extra_json) if getattr(task, "extra_json", None) else {}
    if not isinstance(extra, dict):
        extra = {}
    auto_cfg = dict(extra.get("auto_search") or {}) if isinstance(extra.get("auto_search"), dict) else {}
    last_diff = auto_cfg.get("last_switch_diff") if isinstance(auto_cfg.get("last_switch_diff"), dict) else None
    target_url = ""
    if isinstance(last_diff, dict) and isinstance(last_diff.get("old"), dict):
        target_url = str(last_diff["old"].get("shareurl") or "").strip()
    if not target_url or target_url == current_url:
        # 兜底：从多链接列表里找非当前活跃链接的备用链
        for item in load_share_links(task):
            u = str(item.get("url") or "").strip()
            if u and u != current_url:
                target_url = u
                break
    if not target_url or target_url == current_url:
        raise bad_request("TASK_SHAREURL_ROLLBACK_UNAVAILABLE", "没有可回滚的历史主链接")

    replace_active_link(db, task, target_url, source="rollback")
    auto_cfg["last_rollback"] = {
        "from_shareurl": current_url,
        "to_shareurl": target_url,
        "rolled_back_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    extra["auto_search"] = auto_cfg
    task.extra_json = json.dumps(extra, ensure_ascii=False)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="task.shareurl_rollback",
        target_type="task",
        target_id=str(task_id),
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        success=True,
        detail=f"回滚主链接：{current_url} -> {target_url}",
    )
    operation_logs.write_operation_log(
        db,
        module="drama_auto_search",
        action="rollback_shareurl",
        status="success",
        trigger="manual",
        target_type="task",
        target_id=str(task_id),
        target_name=str(getattr(task, "taskname", "") or ""),
        summary=f"手动回滚主链接至 {target_url[:64]}",
        detail={"from_shareurl": current_url, "to_shareurl": target_url},
    )
    db.commit()
    db.refresh(task)
    return _task_out(db, task)


def _merge_shareurl_passcode(shareurl: str, passcode: str | None) -> str:
    """R2-126: 若调用方单独传 passcode/pwd 且 URL 未带提取码参数，则自动拼接 ?pwd= / &pwd=（去重，保留 # 锚点）。"""
    raw_url = str(shareurl or "").strip()
    code = str(passcode or "").strip()
    if not raw_url or not code:
        return raw_url
    if re.search(r"(?:[?&#](?:pwd|passcode|accessCode|access_code)=)", raw_url, flags=re.IGNORECASE):
        return raw_url
    base, hash_sep, frag = raw_url.partition("#")
    sep = "&" if "?" in base else "?"
    merged = f"{base}{sep}pwd={code}"
    return f"{merged}{hash_sep}{frag}" if hash_sep else merged


@router.post('/share/preview', response_model=SharePreviewOut, dependencies=[Depends(require_permissions(TASK_READ))])
def post_share_preview(payload: SharePreviewIn, db: Session = Depends(get_db)):
    explicit_passcode = str(payload.passcode or payload.pwd or "").strip()
    effective_shareurl = _merge_shareurl_passcode(payload.shareurl, explicit_passcode)
    drive_type = AdapterRegistry.detect_drive_type(effective_shareurl)
    if drive_type is None:
        raise bad_request('TASK_SHAREURL_INVALID', '无法识别的网盘分享链接')
    account_name = payload.account_name or _pick_default_account_name(db, drive_type)
    if payload.account_name and _get_active_account(db, payload.account_name) is None:
        raise not_found('DRIVE_ACCOUNT_NOT_FOUND', '指定账号不存在或不可用')
    manager = DatabaseAccountManager(db, no_login=True)
    task_payload = {"shareurl": effective_shareurl, "account_name": account_name}
    adapter = manager.get_adapter_for_task(task_payload, allow_inactive=True)
    if adapter is None:
        raise not_found('DRIVE_ACCOUNT_NOT_FOUND', '没有可用的驱动账号')
    pwd_id, passcode, extracted_pdir_fid, _ = adapter.extract_url(effective_shareurl)
    if not pwd_id:
        raise bad_request('TASK_SHAREURL_INVALID', '无法解析分享链接')
    effective_passcode = str(passcode or explicit_passcode or "").strip()
    token_response = adapter.get_stoken(pwd_id, effective_passcode)
    stoken = ((token_response or {}).get("data") or {}).get("stoken")
    if not stoken:
        message = (token_response or {}).get("message") or "获取分享 token 失败"
        raise bad_request('TASK_SHARE_TOKEN_FAILED', str(message))
    pdir_fid = payload.pdir_fid if payload.pdir_fid is not None else (extracted_pdir_fid or "")
    detail = adapter.get_detail(pwd_id, stoken, pdir_fid or "")
    data = (detail or {}).get("data") or {}
    if isinstance(data, dict):
        resolved = str(data.get("resolved_pdir_fid") or "").strip()
        if resolved:
            pdir_fid = resolved
    raw_items = (data.get("list") if isinstance(data, dict) else None) or []
    taskname = str(payload.taskname or "")
    pattern = str(payload.pattern or "")
    replace = str(payload.replace or "")
    savepath = str(payload.savepath or "").strip().rstrip("/")
    update_subdir = str(payload.update_subdir or "").strip()
    startfid = str(payload.startfid or "").strip()
    ignore_ext = bool(payload.ignore_extension)

    from app.services.tmdb_settings import get_or_create_tmdb_setting, get_tmdb_runtime_config

    tmdb_cfg = get_tmdb_runtime_config(get_or_create_tmdb_setting(db))
    disable_guessit_fallback = bool(tmdb_cfg.get("disable_guessit_tmdb_fallback_rename") or False)
    tv_tpl = str(tmdb_cfg.get("guessit_tmdb_tv_rename_template") or "").strip()
    movie_tpl = str(tmdb_cfg.get("guessit_tmdb_movie_rename_template") or "").strip()
    tmdb_series_title = None
    tmdb_tv_seasons = None
    tmdb_year = None
    tmdb_id = int(payload.tmdb_id) if payload.tmdb_id is not None else 0
    tmdb_media_type = str(payload.tmdb_media_type or "").strip().lower()
    if not disable_guessit_fallback and tmdb_id > 0 and tmdb_media_type in ("movie", "tv"):
        try:
            from app.services.tmdb_cache import get_tmdb_detail_cached

            configured, detail, _, _episode_weekdays, _row = get_tmdb_detail_cached(db, media_type=tmdb_media_type, tmdb_id=tmdb_id)
            if configured and isinstance(detail, dict):
                tmdb_series_title = detail.get("name") if tmdb_media_type == "tv" else detail.get("title")
                if tmdb_media_type == "tv":
                    raw_seasons = detail.get("seasons")
                    tmdb_tv_seasons = raw_seasons if isinstance(raw_seasons, list) else None
                if tmdb_media_type == "movie":
                    rd = str(detail.get("release_date") or "").strip()
                    if len(rd) >= 4 and rd[:4].isdigit():
                        tmdb_year = int(rd[:4])
        except Exception:
            tmdb_series_title = None

    dir_file_list: list[dict] = []
    dir_filename_list: list[str] = []
    if savepath:
        dest_adapter = None
        account_row = _get_active_account(db, account_name) if account_name else None
        if account_row is not None:
            cfg = AdapterRegistry.parse_config_json(account_row.drive_type, account_row.config_json, account_row.cookie)
            cookie = AdapterRegistry.serialize_config(account_row.drive_type, cfg)
            dest_adapter = AdapterFactory.create_adapter(
                account_row.drive_type,
                cookie,
                0,
                config=cfg,
                account_name=account_row.name,
                no_login=False,
            )
            if dest_adapter is not None:
                try:
                    ok = dest_adapter.init()
                except Exception:
                    ok = None
                if not ok:
                    dest_adapter = None
        normalized = re.sub(r"/+", "/", savepath)
        dest_fid = None
        try:
            fid_list = (dest_adapter.get_fids([normalized]) if dest_adapter is not None else []) or []
            match = None
            for item in fid_list:
                item_path = item.get("file_path") or item.get("path") or item.get("filePath")
                if item_path == normalized:
                    match = item
                    break
            if match is None and fid_list:
                match = fid_list[0]
            if match and match.get("fid"):
                dest_fid = str(match.get("fid"))
        except Exception:
            dest_fid = None
        if dest_fid:
            listing = (dest_adapter.ls_dir(dest_fid, max_items=2000) if dest_adapter is not None else {}) or {}
            dir_file_list = (((listing or {}).get("data") or {}).get("list")) or []
            for raw in dir_file_list:
                if _bool_is_dir(raw):
                    continue
                name = _pick_name(raw)
                if name:
                    dir_filename_list.append(name)

    from app.services.magic_regex import get_enabled_magic_regex_map

    mr = MagicRename(magic_regex=get_enabled_magic_regex_map(db))
    mr.set_taskname(taskname)
    pattern, replace = mr.magic_regex_conv(pattern, replace)
    filter_only_mode = bool(pattern.strip()) and not bool(replace.strip())
    default_transfer_all_mode = (not pattern.strip()) and (not replace.strip()) and (not bool(tmdb_series_title))
    from app.core.net_safety import safe_compile_regex

    try:
        compiled_search = safe_compile_regex(pattern, max_length=2048) if pattern else None
    except (re.error, ValueError) as e:
        raise bad_request("TASK_REGEX_INVALID", f"pattern 正则不合法: {e}")
    try:
        compiled_subdir = safe_compile_regex(update_subdir, max_length=2048) if update_subdir else None
    except (re.error, ValueError) as e:
        raise bad_request("TASK_REGEX_INVALID", f"update_subdir 正则不合法: {e}")
    video_exts = {
        ".3g2",
        ".3gp",
        ".asf",
        ".mp4",
        ".mkv",
        ".avi",
        ".divx",
        ".f4v",
        ".flv",
        ".m4v",
        ".m2t",
        ".m2ts",
        ".mk3d",
        ".mov",
        ".mp2ts",
        ".mpeg",
        ".mpg",
        ".mts",
        ".ogm",
        ".ogv",
        ".qt",
        ".rm",
        ".rmvb",
        ".tp",
        ".trp",
        ".ts",
        ".vob",
        ".webm",
        ".wmv",
        ".xvid",
        ".iso",
        ".cas",
        ".zip"
    }

    def _is_video_name(name: str) -> bool:
        try:
            _base, _ext = os.path.splitext(str(name or ""))
        except Exception as exc:
            logger.debug("splitext failed for %r: %s", name, exc)
            return False
        return bool(_ext) and _ext.lower() in video_exts

    def _to_ts(v):
        try:
            return float(v)
        except Exception as exc:
            logger.debug("float timestamp parse failed for %r: %s", v, exc)
            return None

    start_ts = None
    fid_keep = None
    if startfid:
        start_item = next((f for f in raw_items if str(_pick_fid(f)).strip() == startfid), None)
        if start_item:
            start_ts = _to_ts(_pick_updated_at(start_item))
            if start_ts is None:
                sorted_list = sorted(raw_items, key=lambda x: _to_ts(_pick_updated_at(x)) or 0, reverse=True)
                kept: list[str] = []
                for f in sorted_list:
                    fid = str(_pick_fid(f)).strip()
                    if fid == startfid:
                        break
                    if fid:
                        kept.append(fid)
                fid_keep = set(kept)

    preview_list: list[dict] = []
    for raw in raw_items[: payload.max_items]:
        fid = _pick_fid(raw)
        file_name = _pick_name(raw)
        if not fid or not file_name:
            continue
        is_dir = _bool_is_dir(raw)
        updated_at = _pick_updated_at(raw)
        size = _pick_size(raw)
        include_items = _pick_children_count(raw) if is_dir else None

        item: dict = {
            "fid": fid,
            "fid_token": _pick_fid_token(raw),
            "file_name": file_name,
            "dir": is_dir,
            "updated_at": updated_at,
            "size": size,
            "include_items": include_items,
            "file_name_re": None,
            "file_name_saved": None,
        }

        if is_dir:
            if compiled_subdir:
                if compiled_subdir.search(file_name):
                    item["file_name_re"] = file_name
                else:
                    item["file_name_saved"] = "目录未命中 update_subdir"
            else:
                item["file_name_saved"] = "未启用目录转存"
            preview_list.append(item)
            continue

        if filter_only_mode:
            if startfid:
                if start_ts is not None:
                    if (_to_ts(updated_at) or 0) <= start_ts:
                        item["file_name_saved"] = "起始及之前"
                        preview_list.append(item)
                        continue
                elif fid_keep is not None:
                    if fid not in fid_keep:
                        item["file_name_saved"] = "起始及之前"
                        preview_list.append(item)
                        continue

            matched = (not compiled_search) or bool(compiled_search.search(file_name))
            if not matched:
                item["file_name_saved"] = "未命中过滤规则"
                preview_list.append(item)
                continue

            saved = mr.is_exists(file_name, dir_filename_list, ignore_ext) if dir_filename_list else None
            if saved:
                item["file_name_saved"] = saved
            else:
                item["file_name_re"] = file_name
            preview_list.append(item)
            continue

        if default_transfer_all_mode:
            if startfid:
                if start_ts is not None:
                    if (_to_ts(updated_at) or 0) <= start_ts:
                        item["file_name_saved"] = "起始及之前"
                        preview_list.append(item)
                        continue
                elif fid_keep is not None:
                    if fid not in fid_keep:
                        item["file_name_saved"] = "起始及之前"
                        preview_list.append(item)
                        continue

            saved = mr.is_exists(file_name, dir_filename_list, ignore_ext) if dir_filename_list else None
            if saved:
                item["file_name_saved"] = saved
            else:
                item["file_name_re"] = file_name
            preview_list.append(item)
            continue

        if not _is_video_name(file_name):
            preview_list.append(item)
            continue

        if startfid:
            if start_ts is not None:
                if (_to_ts(updated_at) or 0) <= start_ts:
                    item["file_name_saved"] = "起始及之前"
                    preview_list.append(item)
                    continue
            elif fid_keep is not None:
                if fid not in fid_keep:
                    item["file_name_saved"] = "起始及之前"
                    preview_list.append(item)
                    continue

        search_re = compiled_subdir if (is_dir and compiled_subdir) else compiled_search
        matched = (not search_re) or bool(search_re.search(file_name))
        if matched:
            file_name_re = file_name
            if not is_dir:
                if not disable_guessit_fallback and (not pattern.strip()) and (not replace.strip()) and bool(tmdb_series_title):
                    try:
                        from app.extensions.runtime.guessit_fallback import guessit_media_target

                        file_name_re = (
                            guessit_media_target(
                                file_name,
                                media_type=tmdb_media_type,
                                tmdb_title=(str(tmdb_series_title) if tmdb_series_title else None),
                                tmdb_year=tmdb_year,
                                tv_seasons=tmdb_tv_seasons,
                                tv_rename_template=tv_tpl or None,
                                movie_rename_template=movie_tpl or None,
                                trace_tag="preview",
                            )
                            or file_name
                        )
                    except Exception:
                        file_name_re = file_name
                else:
                    try:
                        file_name_re = mr.sub(pattern, replace, file_name)
                    except re.error as e:
                        detail = str(e)
                        if "invalid group reference" in detail:
                            raise bad_request(
                                "TASK_REGEX_INVALID",
                                "replace 规则不合法: 引用了不存在的捕获分组",
                                detail=detail,
                            ) from e
                        raise bad_request(
                            "TASK_REGEX_INVALID",
                            f"replace 规则不合法: {detail}",
                        ) from e
            saved = mr.is_exists(file_name_re, dir_filename_list, ignore_ext and not is_dir) if dir_filename_list else None
            if saved:
                item["file_name_saved"] = saved
            else:
                item["file_name_re"] = file_name_re
        preview_list.append(item)

    best: dict[str, tuple[tuple[float, float], int]] = {}
    for idx, f in enumerate(preview_list):
        if f.get("file_name_saved"):
            continue
        if f.get("dir"):
            continue
        target = f.get("file_name_re")
        if not target:
            continue
        key = os.path.splitext(target)[0] if ignore_ext else target
        sz = _pick_size(f)
        ts = _to_ts(f.get("updated_at"))
        score = (float(sz) if sz is not None else float("-inf"), ts if ts is not None else float("-inf"))
        prev = best.get(key)
        if prev is None or score > prev[0] or (score == prev[0] and idx > prev[1]):
            best[key] = (score, idx)
    if best:
        keep_idx = set(v[1] for v in best.values())
        for idx, f in enumerate(preview_list):
            if idx in keep_idx:
                continue
            if f.get("file_name_saved") or f.get("dir"):
                continue
            if f.get("file_name_re"):
                f["file_name_saved"] = "重命名冲突（保留最大）"
                f["file_name_re"] = None

    if re.search(r"\{I+\}", replace or ""):
        try:
            start_index = int(payload.sort_index or 1)
        except (TypeError, ValueError):
            start_index = 1
        dest_file_list_for_index = []
        for raw in dir_file_list:
            dest_file_list_for_index.append({"file_name": _pick_name(raw), "dir": _bool_is_dir(raw)})
        mr.set_dir_file_list(dest_file_list_for_index, replace, start_index=start_index)
        mr.sort_file_list(preview_list, start_index=start_index)

    items: list[SharePreviewItemOut] = []
    for it in preview_list:
        items.append(
            SharePreviewItemOut(
                fid=str(it["fid"]),
                fid_token=it.get("fid_token"),
                name=str(it["file_name"]),
                name_re=it.get("file_name_re"),
                is_dir=bool(it.get("dir")),
                updated_at=it.get("updated_at"),
                size=it.get("size"),
                children_count=it.get("include_items") if it.get("dir") else None,
                file_name=str(it["file_name"]),
                file_name_re=it.get("file_name_re"),
                file_name_saved=it.get("file_name_saved"),
                dir=bool(it.get("dir")),
                include_items=it.get("include_items") if it.get("dir") else None,
            )
        )
    return SharePreviewOut(
        drive_type=str(drive_type),
        suggested_account_name=account_name,
        pwd_id=str(pwd_id),
        pdir_fid=str(pdir_fid or ""),
        items=items,
    )


@router.post("/share/preview-batch", response_model=SharePreviewBatchOut, dependencies=[Depends(require_permissions(TASK_READ))])
def post_share_preview_batch(payload: SharePreviewBatchIn, db: Session = Depends(get_db)):
    out, changed = preview_share_batch(db, payload)
    if changed:
        db.commit()
    return out


@router.post('/drive/browse', response_model=DriveBrowseOut, dependencies=[Depends(require_permissions(TASK_READ))])
def post_drive_browse(payload: DriveBrowseIn, db: Session = Depends(get_db)):
    return browse_drive_directory(db, payload)


@router.post('/drive/mkdir', response_model=DriveMkdirOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_drive_mkdir(payload: DriveMkdirIn, db: Session = Depends(get_db)):
    if payload.account_name and _get_active_account(db, payload.account_name) is None:
        raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "指定账号不存在或不可用")
    if not payload.account_name:
        if not payload.shareurl:
            raise bad_request('TASK_ACCOUNT_REQUIRED', '缺少 account_name 或 shareurl')
        drive_type = AdapterRegistry.detect_drive_type(payload.shareurl)
        if drive_type is None:
            raise bad_request('TASK_SHAREURL_INVALID', '无法识别的网盘分享链接')
        payload.account_name = _pick_default_account_name(db, drive_type)
    if not payload.account_name:
        raise not_found('DRIVE_ACCOUNT_NOT_FOUND', '没有可用的驱动账号')
    manager = DatabaseAccountManager(db)
    task_payload = {"shareurl": payload.shareurl or "", "account_name": payload.account_name}
    manager.init_for_tasks([task_payload])
    adapter = manager.get_adapter_for_task(task_payload)
    if adapter is None:
        raise not_found('DRIVE_ACCOUNT_NOT_FOUND', '没有可用的驱动账号')
    response = adapter.mkdir(payload.dir_path)
    return DriveMkdirOut(account_name=str(payload.account_name), dir_path=payload.dir_path, response=response or {})


@router.get("/progress-summary", dependencies=[Depends(require_permissions(TASK_READ))])
def get_drama_progress_summary(db: Session = Depends(get_db)):
    """F-045: 追剧进度视图汇总（基于媒体库真实缓存计算已入库集数、缺集明细与版本计数）。"""
    from app.services.drama_update_progress import compute_task_library_progress, load_library_video_cache_rows

    all_tasks = list_tasks_recent_executions(db, limit=1)
    tmdb_status_map = _load_tmdb_status_map(db, all_tasks)
    tmdb_payload_map = _load_tmdb_payload_map(db, all_tasks)
    video_rows, acc_id_by_name = load_library_video_cache_rows(db)

    items = []
    active_cnt = ended_cnt = disabled_cnt = total_saved = 0
    for t in all_tasks:
        key = _tmdb_cache_key(t)
        tmdb_status = tmdb_status_map.get(key) if key else None
        tmdb_payload = tmdb_payload_map.get(key) if key else None
        # 若按当前语言对未命中 TMDB 缓存，回退按 tmdb_id 查任意已缓存详情以获取权威 number_of_episodes
        if tmdb_payload is None and getattr(t, "tmdb_id", None):
            fallback_row = db.execute(
                select(TMDBMediaCache.payload_json)
                .where(TMDBMediaCache.tmdb_id == int(t.tmdb_id))
                .order_by(TMDBMediaCache.updated_at.desc())
                .limit(1)
            ).scalars().first()
            if fallback_row:
                try:
                    parsed_fb = json.loads(fallback_row)
                    if isinstance(parsed_fb, dict):
                        tmdb_payload = parsed_fb
                except Exception as fb_exc:
                    logger.debug("parse fallback tmdb payload failed: %s", fb_exc)
        extra = {}
        if getattr(t, "extra_json", None):
            try:
                parsed = json.loads(t.extra_json)
                if isinstance(parsed, dict):
                    extra = parsed
            except Exception as extra_exc:
                logger.debug("parse extra_json failed task_id=%s: %s", getattr(t, "id", None), extra_exc)
                extra = {}

        prog = compute_task_library_progress(
            task=t,
            tmdb_payload=tmdb_payload if isinstance(tmdb_payload, dict) else None,
            extra=extra,
            video_rows=video_rows,
            acc_id_by_name=acc_id_by_name,
        )
        saved_eps = int(prog["saved_episodes"])
        saved_files = int(prog["saved_files_count"])
        total_saved += saved_files
        tmdb_ended_flag = bool(_derive_is_ended(prog.get("media_type"), tmdb_status) is True or extra.get("ended") is True)
        execs = getattr(t, "executions", None) or []
        has_success_exec = any(str(getattr(x, "status", "") or "").lower() == "success" for x in execs)
        if not tmdb_ended_flag:
            is_ended = False
        elif not prog.get("is_series", True):
            is_ended = bool(saved_files > 0 or _task_has_transferred_history(t) or has_success_exec)
        else:
            tot_eps = int(prog.get("total_episodes") or 0)
            missing_eps = prog.get("missing_episodes") or []
            is_ended = bool(saved_eps > 0 and not missing_eps and (tot_eps <= 0 or saved_eps >= tot_eps))
        if not t.enabled:
            disabled_cnt += 1
        elif is_ended:
            ended_cnt += 1
        else:
            active_cnt += 1

        recent = execs[0] if execs else None
        items.append(
            {
                "id": int(t.id),
                "task_uid": t.task_uid,
                "name": t.taskname,
                "task_type": t.task_type,
                "account_name": t.account_name or "",
                "savepath": t.savepath or "",
                "enabled": bool(t.enabled),
                "tmdb_id": t.tmdb_id,
                "tmdb_status": tmdb_status,
                "is_ended": is_ended,
                "is_series": bool(prog["is_series"]),
                "media_type": prog["media_type"],
                "saved_episodes": 0 if not prog["is_series"] else saved_eps,
                "saved_files_count": int(prog["saved_files_count"]),
                "saved_episode_numbers": prog["saved_episode_numbers"],
                "missing_episodes": prog["missing_episodes"],
                "variant_counts": prog["variant_counts"],
                "total_episodes": int(prog["total_episodes"]),
                "total_source": prog["total_source"],
                "progress_percent": prog["progress_percent"],
                "last_run_status": getattr(recent, "status", None) if recent else None,
                "last_run_at": recent.started_at.isoformat() if (recent and recent.started_at) else None,
                "last_run_message": (getattr(recent, "message", None) or "")[:200] if recent else "",
            }
        )

    return {
        "summary": {
            "total": len(all_tasks),
            "active": active_cnt,
            "ended": ended_cnt,
            "disabled": disabled_cnt,
            "total_saved_files": total_saved,
        },
        "items": items,
    }
