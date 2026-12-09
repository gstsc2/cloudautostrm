"""Batch C1：追剧任务 DTO 装配、账号解析与专项运维服务（从 api/routes/tasks.py 下沉）。"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from typing import Any

from sqlalchemy import and_, func, or_, select, update as sa_update
from sqlalchemy.orm import Session

from app.core.errors import bad_request, not_found
from app.core.net_safety import humanize_adapter_error
from app.extensions.runtime.account_manager import DatabaseAccountManager
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.models.sync_task import SyncTask
from app.models.sync_task_drama_link import SyncTaskDramaLink
from app.models.task import Task
from app.models.task_savepath_snapshot import TaskSavepathSnapshot
from app.models.tmdb_media_cache import TMDBMediaCache
from app.schemas.resource_search import TaskSuggestionListOut, TaskSuggestionVerifyIn, TaskSuggestionVerifyOut
from app.schemas.task import (
    SavepathSnapshotSyncItemOut,
    SavepathSnapshotSyncOut,
    StopCompletedDramaTasksOut,
    TaskExecutionOut,
    TaskOut,
    TaskShareUrlOut,
)
from app.schemas.task_browse import DriveMkdirIn, DriveMkdirOut
from app.services import audit, operation_logs
from app.services.drama_update_progress import (
    apply_library_fallback,
    build_drama_update_progress,
    compute_task_library_progress,
    evaluate_drama_task_completed,
    load_library_video_cache_rows,
    load_library_video_cache_rows_for_tasks,
    maybe_auto_delete_completed_drama_task,
)
from app.services.resource_search import fetch_task_suggestions, verify_task_suggestions
from app.services.task_savepath_snapshot import capture_and_upsert_snapshot
from app.services.task_share_links import load_share_links, replace_active_link
from app.services.tasks import create_task, get_task, list_tasks_recent_executions
from app.services.tmdb_settings import get_or_create_tmdb_setting, get_tmdb_runtime_config

logger = logging.getLogger(__name__)

_MOVIE_ENDED_STATUSES = {"released"}
_MOVIE_PENDING_STATUSES = {"in production", "post production", "planned", "rumored"}


def execution_out(item: Any) -> TaskExecutionOut:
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


def tmdb_lang_pair(db: Session) -> tuple[str, str]:
    cfg = get_tmdb_runtime_config(get_or_create_tmdb_setting(db))
    language = str(cfg.get("language") or "zh-CN").strip() or "zh-CN"
    poster_language = str(cfg.get("poster_language") or "zh-CN").strip() or "zh-CN"
    return language, poster_language


def tmdb_cache_key(item: Any) -> tuple[str, int] | None:
    tmdb_id = getattr(item, "tmdb_id", None)
    if tmdb_id is None:
        return None
    try:
        tid = int(tmdb_id)
    except Exception as exc:
        logger.debug("tmdb_cache_key parse failed tmdb_id=%r: %s", tmdb_id, exc)
        return None
    if tid <= 0:
        return None
    mt = str(getattr(item, "tmdb_media_type", None) or "").strip().lower()
    if mt not in ("movie", "tv"):
        return None
    return mt, tid


def load_tmdb_status_map(db: Session, items: list[object]) -> dict[tuple[str, int], str | None]:
    keys: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for item in items:
        key = tmdb_cache_key(item)
        if key is None or key in seen:
            continue
        seen.add(key)
        keys.append(key)
    if not keys:
        return {}

    language, poster_language = tmdb_lang_pair(db)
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


def load_tmdb_payload_map(db: Session, items: list[object]) -> dict[tuple[str, int], dict[str, object] | None]:
    keys: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for item in items:
        if str(getattr(item, "task_type", "") or "") != "drama":
            continue
        key = tmdb_cache_key(item)
        if key is None or key in seen or key[0] != "tv":
            continue
        seen.add(key)
        keys.append(key)
    if not keys:
        return {}

    language, poster_language = tmdb_lang_pair(db)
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
        except Exception as exc:
            logger.debug("parse tmdb payload_json failed key=%s: %s", key, exc)
            parsed = None
        out[key] = parsed if isinstance(parsed, dict) else None
    return out


def load_savepath_snapshot_map(db: Session, items: list[object]) -> dict[str, TaskSavepathSnapshot]:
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


def get_tmdb_status(db: Session, mt: str, tid: int) -> str | None:
    language, poster_language = tmdb_lang_pair(db)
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


def load_sync_task_uids_map(db: Session, items: list[object]) -> dict[str, list[str]]:
    task_uids = [str(getattr(item, "task_uid", "") or "").strip() for item in items]
    task_uids = [uid for uid in task_uids if uid]
    if not task_uids:
        return {}
    rows = (
        db.execute(
            select(SyncTaskDramaLink.task_uid, SyncTaskDramaLink.sync_task_uid)
            .join(SyncTask, SyncTaskDramaLink.sync_task_uid == SyncTask.uid)
            .where(SyncTaskDramaLink.task_uid.in_(task_uids))
            .order_by(SyncTaskDramaLink.task_uid.asc(), SyncTaskDramaLink.sort_order.asc(), SyncTaskDramaLink.sync_task_uid.asc())
        )
        .all()
    )
    result: dict[str, list[str]] = {uid: [] for uid in task_uids}
    for task_uid, sync_task_uid in rows:
        uid = str(task_uid or "").strip()
        sync_uid = str(sync_task_uid or "").strip()
        if uid and sync_uid:
            result.setdefault(uid, []).append(sync_uid)
    return result


def derive_is_ended(media_type: str | None, tmdb_status: str | None) -> bool | None:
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


def task_has_transferred_history(item: Any) -> bool:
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


def compute_subscription_completed(
    item: Any,
    *,
    tmdb_is_ended: bool | None,
    drama_update_progress: Any,
    extra: dict[str, Any],
    raw_executions: list[Any],
    saved_files_count: int = 0,
) -> bool:
    """v2.37.7: 区分「TMDB 已上映/已完结」与「本订阅任务确实已转存/追平完成」。"""
    ended_flag = bool(tmdb_is_ended is True or extra.get("ended") is True)
    if not ended_flag:
        return False
    mt = str(getattr(item, "tmdb_media_type", "") or extra.get("media_type") or "").strip().lower()
    if mt == "movie":
        has_success_exec = any(str(getattr(x, "status", "") or "").lower() == "success" for x in (raw_executions or []))
        return bool(saved_files_count > 0 or task_has_transferred_history(item) or has_success_exec)
    if mt == "tv":
        if drama_update_progress is not None and getattr(drama_update_progress, "available", False):
            return bool(getattr(drama_update_progress, "is_latest", False))
        return False
    return bool(extra.get("ended") is True and task_has_transferred_history(item))


def load_library_eps_map(db: Session, items: list[object], tmdb_payload_map: dict | None) -> dict[str, list[int]]:
    """批量计算「每个追剧任务在媒体库里已入库的集号」，仅对按需兜底的任务下推 SQL 过滤查询（避免全表扫 lsdir_cache）。"""
    out: dict[str, list[int]] = {}
    candidates = [
        it
        for it in items
        if str(getattr(it, "task_type", "") or "") == "drama"
        and str(getattr(it, "tmdb_media_type", "") or "") == "tv"
    ]
    if not candidates:
        return out
    try:
        video_rows, acc_id_by_name = load_library_video_cache_rows_for_tasks(db, candidates, tmdb_payload_map)
    except Exception as exc:
        logger.warning("加载媒体库缓存失败，跳过追剧进度兜底：%s", exc)
        return out
    norm_fp_cache: dict[str, str] = {}
    for it in candidates:
        key = tmdb_cache_key(it)
        tmdb_payload = tmdb_payload_map.get(key) if (key and isinstance(tmdb_payload_map, dict)) else None
        extra: dict[str, Any] = {}
        raw_extra = getattr(it, "extra_json", None)
        if raw_extra:
            try:
                parsed = json.loads(raw_extra)
                if isinstance(parsed, dict):
                    extra = parsed
            except Exception as exc:
                logger.warning("任务 %s 的 extra_json 解析失败：%s", getattr(it, "id", ""), exc)
        try:
            prog = compute_task_library_progress(
                task=it,
                tmdb_payload=tmdb_payload if isinstance(tmdb_payload, dict) else None,
                extra=extra,
                video_rows=video_rows,
                acc_id_by_name=acc_id_by_name,
                norm_fp_cache=norm_fp_cache,
            )
        except Exception as exc:
            logger.warning("任务 %s 追剧进度兜底计算失败：%s", getattr(it, "id", ""), exc)
            continue
        eps = prog.get("saved_episode_numbers") or []
        if eps:
            out[str(getattr(it, "task_uid", "") or "").strip()] = [int(n) for n in eps]
    return out


def task_out(
    db: Session,
    item: Any,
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
                .join(SyncTask, SyncTaskDramaLink.sync_task_uid == SyncTask.uid)
                .where(SyncTaskDramaLink.task_uid == task_uid)
                .order_by(SyncTaskDramaLink.sort_order.asc())
            ).scalars().all()
            if str(x or "").strip()
        ]

    tmdb_status: str | None = None
    tmdb_is_ended: bool | None = None
    drama_update_progress = None
    key = tmdb_cache_key(item)
    if key is not None:
        tmdb_status = tmdb_status_map.get(key) if isinstance(tmdb_status_map, dict) else get_tmdb_status(db, key[0], key[1])
        if tmdb_status is not None:
            tmdb_is_ended = derive_is_ended(key[0], tmdb_status)
        if (
            key[0] == "tv"
            and str(getattr(item, "task_type", "") or "") == "drama"
            and isinstance(tmdb_payload_map, dict)
            and isinstance(snapshot_map, dict)
        ):
            snapshot = snapshot_map.get(task_uid)
            if snapshot:
                drama_update_progress = build_drama_update_progress(
                    tmdb_details=tmdb_payload_map.get(key),
                    snapshot=snapshot,
                )
                eps_map = library_eps_map
                if eps_map is None:
                    eps_map = load_library_eps_map(db, [item], tmdb_payload_map) if not drama_update_progress.available else {}
                if isinstance(eps_map, dict):
                    drama_update_progress = apply_library_fallback(
                        drama_update_progress,
                        library_episode_numbers=eps_map.get(task_uid),
                    )

    parsed_extra = json.loads(item.extra_json) if item.extra_json else {}
    subscription_completed = compute_subscription_completed(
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
        executions=[execution_out(x) for x in raw_executions[:3]],
        created_at=item.created_at,
        updated_at=item.updated_at,
    )


def pick_default_account_name(db: Session, drive_type: str) -> str | None:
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


def pick_any_default_account(db: Session) -> DriveAccount | None:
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


def get_active_account(db: Session, account_name: str) -> DriveAccount | None:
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


def list_tasks_enriched(
    db: Session,
    *,
    page: int | None,
    page_size: int | None,
    q: str | None,
    enabled: bool | None,
    executions_limit: int,
) -> list[TaskOut]:
    items = list_tasks_recent_executions(
        db,
        limit=executions_limit,
        page=page,
        page_size=page_size,
        q=q,
        enabled=enabled,
    )
    tmdb_status_map = load_tmdb_status_map(db, items)
    tmdb_payload_map = load_tmdb_payload_map(db, items)
    snapshot_map = load_savepath_snapshot_map(db, items)
    sync_task_uids_map = load_sync_task_uids_map(db, items)
    # 仅对存在快照但快照本身解析不出已存集数（需要媒体库兜底）的 TV 追剧任务查 lsdir_cache，
    # 绝大多数已有完整快照的任务直接 0 查询跳过，消除 GET /api/tasks 全表扫 lsdir_cache 慢加载。
    fallback_needed_items: list[object] = []
    for item in items:
        if str(getattr(item, "task_type", "") or "") != "drama":
            continue
        key = tmdb_cache_key(item)
        if key is None or key[0] != "tv":
            continue
        uid = str(getattr(item, "task_uid", "") or "").strip()
        snap = snapshot_map.get(uid)
        if snap is None:
            continue
        pre_prog = build_drama_update_progress(
            tmdb_details=tmdb_payload_map.get(key),
            snapshot=snap,
        )
        if (not pre_prog.available) and pre_prog.tmdb_episode is not None:
            fallback_needed_items.append(item)
    library_eps_map = load_library_eps_map(db, fallback_needed_items, tmdb_payload_map) if fallback_needed_items else {}
    return [
        task_out(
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


def fetch_task_suggestions_view(
    db: Session,
    *,
    q: str,
    d: int,
    drive_type: str,
    drive_types: str,
    sources: str,
    refresh: bool,
    force: bool,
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
    except Exception as exc:
        # R2-38: 异常必须明确返回 success=False，不再包装成成功空列表
        return TaskSuggestionListOut(success=False, message=humanize_adapter_error(exc), data=[])


def verify_task_suggestions_view(db: Session, payload: TaskSuggestionVerifyIn) -> TaskSuggestionVerifyOut:
    result, changed = verify_task_suggestions(db, payload.shareurls, account_name=payload.account_name)
    if changed:
        db.commit()
    return TaskSuggestionVerifyOut(**result)


def stop_completed_drama_tasks(
    db: Session,
    *,
    actor_user_id: int,
    client_ip: str | None,
    user_agent: str | None,
) -> StopCompletedDramaTasksOut:
    language, poster_language = tmdb_lang_pair(db)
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
                    and_(Task.tmdb_media_type == "tv", TMDBMediaCache.status.in_(["Ended", "Canceled"])),
                    and_(Task.tmdb_media_type == "movie", TMDBMediaCache.status.in_(["Released"])),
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
        actor_user_id=actor_user_id,
        action="task.drama.stop_completed",
        target_type="task",
        target_id="drama",
        ip=client_ip,
        user_agent=user_agent,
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


def sync_drama_savepath_snapshots(
    db: Session,
    *,
    actor_user_id: int,
    client_ip: str | None,
    user_agent: str | None,
) -> SavepathSnapshotSyncOut:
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

    synced = skipped = failed = 0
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
        except Exception as exc:
            msg = str(exc) or type(exc).__name__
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
        actor_user_id=actor_user_id,
        action="task.drama.sync_savepath_snapshots",
        target_type="task",
        target_id="drama",
        ip=client_ip,
        user_agent=user_agent,
        success=True,
        detail=f"checked={checked}, synced={synced}, skipped={skipped}, failed={failed}",
    )
    db.commit()
    return SavepathSnapshotSyncOut(checked=checked, synced=synced, skipped=skipped, failed=failed, items=out_items)


def clone_existing_task(
    db: Session,
    *,
    task_id: int,
    actor_user_id: int,
    client_ip: str | None,
    user_agent: str | None,
) -> TaskOut:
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
        actor_user_id=actor_user_id,
        action="task.clone",
        target_type="task",
        target_id=str(cloned.id),
        ip=client_ip,
        user_agent=user_agent,
        success=True,
        detail=f"cloned_from={orig.id}",
    )
    db.commit()
    db.refresh(cloned)
    return task_out(db, cloned)


def rollback_task_shareurl(
    db: Session,
    *,
    task_id: int,
    actor_user_id: int,
    client_ip: str | None,
    user_agent: str | None,
) -> TaskOut:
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
        actor_user_id=actor_user_id,
        action="task.shareurl_rollback",
        target_type="task",
        target_id=str(task_id),
        ip=client_ip,
        user_agent=user_agent,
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
    return task_out(db, task)


def mkdir_for_task_drive(db: Session, payload: DriveMkdirIn) -> DriveMkdirOut:
    if payload.account_name and get_active_account(db, payload.account_name) is None:
        raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "指定账号不存在或不可用")
    if not payload.account_name:
        if not payload.shareurl:
            raise bad_request("TASK_ACCOUNT_REQUIRED", "缺少 account_name 或 shareurl")
        drive_type = AdapterRegistry.detect_drive_type(payload.shareurl)
        if drive_type is None:
            raise bad_request("TASK_SHAREURL_INVALID", "无法识别的网盘分享链接")
        payload.account_name = pick_default_account_name(db, drive_type)
    if not payload.account_name:
        raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "没有可用的驱动账号")
    manager = DatabaseAccountManager(db)
    task_payload = {"shareurl": payload.shareurl or "", "account_name": payload.account_name}
    manager.init_for_tasks([task_payload])
    adapter = manager.get_adapter_for_task(task_payload)
    if adapter is None:
        raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "没有可用的驱动账号")
    response = adapter.mkdir(payload.dir_path)
    return DriveMkdirOut(account_name=str(payload.account_name), dir_path=payload.dir_path, response=response or {})


def build_drama_progress_summary(db: Session) -> dict[str, Any]:
    """F-045: 追剧进度视图汇总（基于媒体库真实缓存按需 SQL 下推计算已入库集数、缺集明细与版本计数）。"""
    all_tasks = list_tasks_recent_executions(db, limit=1)
    tmdb_status_map = load_tmdb_status_map(db, all_tasks)
    tmdb_payload_map = load_tmdb_payload_map(db, all_tasks)
    # 批量补齐跨语言/电影缺失的 TMDB 兜底载荷，消除循环内 N+1 查询
    missing_tids = sorted(
        {
            int(t.tmdb_id)
            for t in all_tasks
            if getattr(t, "tmdb_id", None)
            and (tmdb_cache_key(t) is None or tmdb_payload_map.get(tmdb_cache_key(t)) is None)
        }
    )
    fallback_payload_by_tid: dict[int, dict[str, Any]] = {}
    if missing_tids:
        fb_rows = db.execute(
            select(TMDBMediaCache.tmdb_id, TMDBMediaCache.payload_json)
            .where(TMDBMediaCache.tmdb_id.in_(missing_tids))
            .order_by(TMDBMediaCache.updated_at.desc())
        ).all()
        for tid_val, raw_fb in fb_rows:
            tid_int = int(tid_val)
            if tid_int in fallback_payload_by_tid or not raw_fb:
                continue
            try:
                parsed_fb = json.loads(raw_fb)
                if isinstance(parsed_fb, dict):
                    fallback_payload_by_tid[tid_int] = parsed_fb
            except Exception as fb_exc:
                logger.debug("parse fallback tmdb payload failed: %s", fb_exc)

    merged_payload_map: dict[Any, Any] = dict(tmdb_payload_map)
    for t in all_tasks:
        key = tmdb_cache_key(t)
        if key and merged_payload_map.get(key) is None and getattr(t, "tmdb_id", None):
            fb = fallback_payload_by_tid.get(int(t.tmdb_id))
            if fb is not None:
                merged_payload_map[key] = fb

    video_rows, acc_id_by_name = load_library_video_cache_rows_for_tasks(db, all_tasks, merged_payload_map)
    norm_fp_cache: dict[str, str] = {}

    from app.services.drama_quality_policy import (
        normalize_quality_state,
        prune_quality_state,
        resolve_effective_quality_policy,
    )
    from app.services.system_settings import get_drama_quality_policy

    global_quality_policy = get_drama_quality_policy(db)

    items: list[dict[str, Any]] = []
    active_cnt = ended_cnt = disabled_cnt = total_saved = 0
    quality_waiting_tasks = 0
    quality_waiting_episodes = 0
    quality_upgraded_episodes = 0
    for t in all_tasks:
        key = tmdb_cache_key(t)
        tmdb_status = tmdb_status_map.get(key) if key else None
        tmdb_payload = merged_payload_map.get(key) if key else None
        if tmdb_payload is None and getattr(t, "tmdb_id", None):
            tmdb_payload = fallback_payload_by_tid.get(int(t.tmdb_id))

        extra: dict[str, Any] = {}
        if getattr(t, "extra_json", None):
            try:
                parsed = json.loads(t.extra_json)
                if isinstance(parsed, dict):
                    extra = parsed
            except Exception as extra_exc:
                logger.debug("parse extra_json failed task_id=%s: %s", getattr(t, "id", None), extra_exc)

        prog = compute_task_library_progress(
            task=t,
            tmdb_payload=tmdb_payload if isinstance(tmdb_payload, dict) else None,
            extra=extra,
            video_rows=video_rows,
            acc_id_by_name=acc_id_by_name,
            norm_fp_cache=norm_fp_cache,
        )
        saved_eps = int(prog["saved_episodes"])
        saved_files = int(prog["saved_files_count"])
        total_saved += saved_files
        tmdb_ended_flag = bool(derive_is_ended(prog.get("media_type"), tmdb_status) is True or extra.get("ended") is True)
        execs = getattr(t, "executions", None) or []
        has_success_exec = any(str(getattr(x, "status", "") or "").lower() == "success" for x in execs)
        if not tmdb_ended_flag:
            is_ended = False
        elif not prog.get("is_series", True):
            is_ended = bool(saved_files > 0 or task_has_transferred_history(t) or has_success_exec)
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

        eff_qp = resolve_effective_quality_policy(
            global_quality_policy,
            task_or_data=t,
            tmdb_genres=(tmdb_payload.get("genres") if isinstance(tmdb_payload, dict) else None),
        )
        q_state = prune_quality_state(normalize_quality_state(extra.get("quality_state")))
        pending_wait_count = len(q_state.get("pending_episodes") or {})
        upgraded_count = len(q_state.get("upgraded_episodes") or {})
        hq_unavailable_hint = bool(q_state.get("high_quality_unavailable_hint"))
        if pending_wait_count > 0:
            quality_waiting_tasks += 1
            quality_waiting_episodes += pending_wait_count
        quality_upgraded_episodes += upgraded_count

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
                "quality_policy_enabled": bool(eff_qp.enabled),
                "quality_mode": eff_qp.mode if eff_qp.enabled else "fast",
                "pending_wait_count": pending_wait_count,
                "upgraded_count": upgraded_count,
                "high_quality_unavailable_hint": hq_unavailable_hint,
            }
        )

    return {
        "summary": {
            "total": len(all_tasks),
            "active": active_cnt,
            "ended": ended_cnt,
            "disabled": disabled_cnt,
            "total_saved_files": total_saved,
            "quality_waiting_tasks": quality_waiting_tasks,
            "quality_waiting_episodes": quality_waiting_episodes,
            "quality_upgraded_episodes": quality_upgraded_episodes,
        },
        "items": items,
    }


def flush_pending_quality_wait(
    *,
    task_id: int,
    actor_user: Any,
    client_ip: str | None,
    user_agent: str | None = None,
    session_factory: Any = None,
    account_manager: DatabaseAccountManager | None = None,
) -> dict[str, Any]:
    """v2.59.0 Stage 1: 跳过等待高画质窗口立刻转存当前挂起版本（零长 DB 会话，严格透出失败/跳过态并按需触发联动）。"""
    from app.db.session import SessionLocal
    from app.extensions.runtime.execution_log import ExecutionLog
    from app.extensions.runtime.task_executor import TaskExecutor
    from app.services.background_jobs import background_job_manager
    from app.services.drama_linked_pipeline import run_drama_linked_pipeline
    from app.services.drama_quality_policy import normalize_quality_state
    from app.services.sync_task_triggers import should_trigger_linked_sync_for_drama_execution

    sf = session_factory or SessionLocal
    with sf() as db:
        task = get_task(db, task_id)
        raw_extra: dict[str, Any] = {}
        if getattr(task, "extra_json", None):
            try:
                parsed = json.loads(task.extra_json)
                if isinstance(parsed, dict):
                    raw_extra = parsed
            except (TypeError, ValueError) as exc:
                logger.debug("flush_pending_quality_wait parse extra_json failed task_id=%s: %s", task_id, exc)
        q_state = normalize_quality_state(raw_extra.get("quality_state"))
        pending_before = len(q_state.get("pending_episodes") or {})
        is_drama = str(getattr(task, "task_type", "") or "") == "drama"
        drama_uid = str(getattr(task, "task_uid", "") or "").strip()
        task_account_name = str(getattr(task, "account_name", "") or "").strip()
        task_savepath = str(getattr(task, "savepath", "") or "").strip()
        db.expunge(task)

    execution = TaskExecutor(None).run_task(
        task,
        keep_runtime_tree=is_drama,
        repair_banned_after=True,
        account_manager=account_manager,
        audit_actor=actor_user,
        audit_source=audit.SOURCE_MANUAL,
        audit_ip=client_ip,
        force_bypass_quality_wait=True,
    )

    exec_status = str(getattr(execution, "status", "") or "").strip().lower()
    is_ok = exec_status in ("success", "partial")
    exec_msg = str(getattr(execution, "message", "") or "").strip()
    should_link = bool(is_drama and is_ok and should_trigger_linked_sync_for_drama_execution(execution))

    remaining_pending = 0
    linked_account_id: int | None = None
    resolved_account_name = task_account_name or str(
        getattr(getattr(execution, "_runtime_adapter", None), "account_name", "") or ""
    ).strip()
    resolved_savepath = task_savepath or str(
        (getattr(execution, "_runtime_task_data", None) or {}).get("savepath") or ""
    ).strip()
    runtime_tree = getattr(execution, "_runtime_tree", None)
    changed_dirs = getattr(runtime_tree, "_changed_relative_dirs", None) if runtime_tree is not None else None
    changed_relative_dirs = list(changed_dirs) if isinstance(changed_dirs, list) else []

    with sf() as db:
        fresh = db.get(Task, int(task_id))
        if fresh is not None and getattr(fresh, "extra_json", None):
            try:
                parsed2 = json.loads(fresh.extra_json)
                if isinstance(parsed2, dict):
                    remaining_pending = len(normalize_quality_state(parsed2.get("quality_state")).get("pending_episodes") or {})
            except (TypeError, ValueError) as exc:
                logger.debug("flush_pending_quality_wait parse updated extra_json failed task_id=%s: %s", task_id, exc)
        if should_link and resolved_account_name:
            found_acc_id = db.execute(
                select(DriveAccount.id).where(DriveAccount.name == resolved_account_name)
            ).scalars().first()
            linked_account_id = int(found_acc_id) if found_acc_id else None
        actor_uid = getattr(actor_user, "id", None)
        audit.write_audit_log(
            db,
            actor_user_id=int(actor_uid) if actor_uid is not None else None,
            action="task.quality.flush_pending",
            target_type="task",
            target_id=str(task_id),
            ip=client_ip,
            user_agent=user_agent,
            success=is_ok,
            detail=f"pending_before={pending_before} remaining_pending={remaining_pending} exec_status={exec_status}",
        )
        db.commit()

    linked_triggered = False
    if should_link and drama_uid and linked_account_id and resolved_savepath:
        tid_for_link = int(task_id) or None
        acc_id_for_link = int(linked_account_id)

        def _linked_job(_ctx: Any) -> dict[str, Any]:
            return run_drama_linked_pipeline(
                drama_task_uid=drama_uid,
                drama_task_id=tid_for_link,
                drama_account_id=acc_id_for_link,
                drama_savepath=resolved_savepath,
                changed_relative_dirs=changed_relative_dirs,
                source="api.tasks.quality.flush_pending",
                log=ExecutionLog(),
            )

        background_job_manager.submit(
            "sync_trigger",
            _linked_job,
            name=f"追剧联动:{drama_uid[:16]}",
            max_concurrency=1,
            stoppable=False,
        )
        linked_triggered = True

    if is_ok:
        if exec_status == "partial":
            msg = (
                f"已绕过等待窗口执行转存，但仅部分完成（{exec_msg or '部分文件受限'}；"
                f"原挂起 {pending_before} 项，剩余挂起 {remaining_pending} 项）"
            )
        else:
            msg = f"已绕过等待窗口执行转存（原挂起 {pending_before} 项，剩余挂起 {remaining_pending} 项）"
    elif exec_status == "skipped":
        msg = f"绕过等待窗口执行被跳过：{exec_msg or '不满足任务运行条件'}"
    else:
        msg = f"绕过等待窗口执行失败：{exec_msg or '任务执行异常'}"

    return {
        "ok": is_ok,
        "task_id": int(task_id),
        "flushed_pending_before": pending_before,
        "remaining_pending": remaining_pending,
        "linked_sync_triggered": linked_triggered,
        "execution": execution_out(execution).model_dump(mode="json"),
        "message": msg,
    }
