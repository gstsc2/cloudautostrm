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
    resolve_tasks_library_progress_batch,
    series_coverage_complete,
)
from app.services.resource_search import fetch_task_suggestions, verify_task_suggestions
from app.services.task_savepath_snapshot import capture_and_upsert_snapshot, matching_snapshot
from app.services.task_share_links import load_share_links, replace_active_link
from app.services.tasks import create_task, get_task, list_tasks_recent_executions
from app.services.tmdb_settings import DEFAULT_TMDB_SETTING_ID, get_tmdb_runtime_config
from app.models.tmdb_setting import TMDBSetting

logger = logging.getLogger(__name__)

_MOVIE_ENDED_STATUSES = {"released"}
_MOVIE_PENDING_STATUSES = {"in production", "post production", "planned", "rumored"}


def execution_out(item: Any, *, include_run_log: bool = True) -> TaskExecutionOut:
    from app.services.drama_candidate_log import safe_log

    return TaskExecutionOut(
        id=item.id,
        task_id=item.task_id,
        status=item.status,
        started_at=item.started_at,
        finished_at=item.finished_at,
        tree_summary=item.tree_summary,
        message=safe_log(item.message),
        stage=getattr(item, "stage", None),
        run_log=safe_log(getattr(item, "run_log", None)) if include_run_log else None,
        adapter_snapshot=json.loads(item.adapter_snapshot) if item.adapter_snapshot else {},
        plugins_snapshot=json.loads(item.plugins_snapshot) if item.plugins_snapshot else [],
    )


def tmdb_lang_pair(db: Session) -> tuple[str, str]:
    stored = db.get(TMDBSetting, DEFAULT_TMDB_SETTING_ID)
    cfg = get_tmdb_runtime_config(stored) if stored else {}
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
            select(TMDBMediaCache.media_type, TMDBMediaCache.tmdb_id, TMDBMediaCache.payload_json)
            .where(
                TMDBMediaCache.language == language,
                TMDBMediaCache.poster_language == poster_language,
                or_(*conds),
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
    tmdb_details: dict | None = None,
    snapshot: TaskSavepathSnapshot | None = None,
    library: dict | None = None,
) -> bool:
    """v2.37.7: 区分「TMDB 已上映/已完结」与「本订阅任务确实已转存/追平完成」。"""
    ended_flag = bool(tmdb_is_ended is True or extra.get("ended") is True)
    if not ended_flag:
        return False
    mt = str(getattr(item, "tmdb_media_type", "") or extra.get("media_type") or "").strip().lower()
    if mt == "movie":
        has_success_exec = any(str(getattr(x, "status", "") or "").lower() == "success" for x in (raw_executions or []))
        return bool(saved_files_count > 0 or task_has_transferred_history(item) or has_success_exec)
    if not library or not library.get("slots_verified"):
        return False
    from app.services.drama_update_progress import season_completion_blocker

    if season_completion_blocker(library, library.get("_group_details") or tmdb_details, extra, for_write=False):
        return False
    if mt == "tv" and getattr(item, "tmdb_id", None):
        return series_coverage_complete(drama_update_progress, details=tmdb_details, snapshot=snapshot,
                                        library=library, extra=extra)
    total = library.get("total_episodes") or 0
    return bool(total > 0 and library.get("saved_episodes", 0) >= total and not library.get("missing_episodes"))


def load_library_eps_map(db: Session, items: list[object], tmdb_payload_map: dict | None) -> dict[str, dict]:
    """批量计算「每个追剧任务在媒体库里已入库的集号」，仅对按需兜底的任务下推 SQL 过滤查询（避免全表扫 lsdir_cache）。"""
    out: dict[str, dict] = {}
    candidates = [
        it
        for it in items
        if str(getattr(it, "task_type", "") or "") == "drama"
        and str(getattr(it, "tmdb_media_type", "") or "tv") == "tv"
    ]
    if not candidates:
        return out
    extra_by_tid: dict[int, dict[str, Any]] = {}
    for it in candidates:
        tid = int(getattr(it, "id", 0) or 0)
        raw_extra = getattr(it, "extra_json", None)
        if raw_extra:
            try:
                parsed = json.loads(raw_extra)
                if isinstance(parsed, dict):
                    extra_by_tid[tid] = parsed
            except Exception as exc:
                logger.warning("任务 %s 的 extra_json 解析失败：%s", tid, exc)
    try:
        from app.services.drama_update_progress import _progress_orders
        orders = _progress_orders(db, candidates, cache_language=tmdb_lang_pair(db)[0])
        prog_map = resolve_tasks_library_progress_batch(db, candidates, tmdb_payload_map, extra_by_tid, orders=orders)
    except Exception as exc:
        logger.warning("加载媒体库进度索引失败，跳过追剧进度兜底：%s", exc)
        return out
    for it in candidates:
        tid = int(getattr(it, "id", 0) or 0)
        out[str(getattr(it, "task_uid", "") or "").strip()] = prog_map.get(tid) or {}
    return out


def task_out(
    db: Session,
    item: Any,
    *,
    tmdb_status_map: dict[tuple[str, int], str | None] | None = None,
    tmdb_payload_map: dict[tuple[str, int], dict[str, object] | None] | None = None,
    snapshot_map: dict[str, TaskSavepathSnapshot] | None = None,
    sync_task_uids_map: dict[str, list[str]] | None = None,
    library_eps_map: dict[str, dict | list[int]] | None = None,
    include_run_log: bool = True, output_model=TaskOut,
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
    tmdb_poster_path: str | None = None
    tmdb_next_air_date: str | None = None
    drama_update_progress = None
    cached_payload = snapshot = None
    library = (library_eps_map or {}).get(task_uid) or {}
    key = tmdb_cache_key(item)
    if key is not None:
        tmdb_status = tmdb_status_map.get(key) if isinstance(tmdb_status_map, dict) else get_tmdb_status(db, key[0], key[1])
        if tmdb_status is not None:
            tmdb_is_ended = derive_is_ended(key[0], tmdb_status)
        if isinstance(tmdb_payload_map, dict):
            cached_payload = tmdb_payload_map.get(key)
        elif str(getattr(item, "task_type", "") or "") == "drama":
            cached_payload = load_tmdb_payload_map(db, [item]).get(key)
        if isinstance(cached_payload, dict):
            if not tmdb_status and cached_payload.get("status"):
                tmdb_status = str(cached_payload["status"])
                tmdb_is_ended = derive_is_ended(key[0], tmdb_status)
            raw_poster = str(cached_payload.get("poster_path") or "").strip()
            tmdb_poster_path = raw_poster or None
            next_ep = cached_payload.get("next_episode_to_air")
            if isinstance(next_ep, dict):
                raw_air = str(next_ep.get("air_date") or "").strip()
                tmdb_next_air_date = raw_air or None
        if key[0] == "tv" and item.task_type == "drama":
            if snapshot_map is None:
                snapshot_map = load_savepath_snapshot_map(db, [item])
            snapshot = matching_snapshot(item, snapshot_map.get(task_uid))
            if library_eps_map is None:
                library_eps_map = load_library_eps_map(db, [item], {key: cached_payload})
            value = library_eps_map.get(task_uid) or {}
            library = {"saved_episode_numbers": value} if isinstance(value, list) else value
            cached_payload = library.get("_group_details") or cached_payload
            drama_update_progress = apply_library_fallback(
                build_drama_update_progress(tmdb_details=cached_payload, snapshot=snapshot),
                library=library,
                library_episode_numbers=library.get("saved_episode_numbers"),
                library_season_episodes=library.get("saved_season_episodes"),
            )
            if not library.get("slots_verified"):
                drama_update_progress.slots_verified = False
            if library.get("total_source") == "upstream_unavailable":
                drama_update_progress.reason = "upstream_unavailable"

    parsed_extra = json.loads(item.extra_json) if item.extra_json else {}
    if key is None and item.task_type == "drama" and isinstance(parsed_extra, dict) and parsed_extra.get("ended"):
        if library_eps_map is None:
            library_eps_map = load_library_eps_map(db, [item], {})
        library = library_eps_map.get(task_uid) or {}
    subscription_completed = compute_subscription_completed(
        item,
        tmdb_is_ended=tmdb_is_ended,
        drama_update_progress=drama_update_progress,
        extra=parsed_extra if isinstance(parsed_extra, dict) else {},
        raw_executions=raw_executions,
        tmdb_details=cached_payload,
        snapshot=snapshot,
        library=library,
    )

    return output_model(
        episode_order_mode=getattr(item, "episode_order_mode", "aired"),
        tmdb_episode_group_id=getattr(item, "tmdb_episode_group_id", None),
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
        tmdb_poster_path=tmdb_poster_path,
        tmdb_next_air_date=tmdb_next_air_date,
        subscription_completed=subscription_completed,
        drama_update_progress=drama_update_progress,
        progress_evidence=library.get("progress_evidence") if isinstance(library, dict) else None,
        enabled=item.enabled,
        addition=json.loads(item.addition_json) if item.addition_json else {},
        extra=parsed_extra,
        executions=[execution_out(x, include_run_log=include_run_log) for x in raw_executions[:3]],
        created_at=item.created_at,
        updated_at=item.updated_at,
    )


def pick_default_account_name(db: Session, drive_type: str) -> str | None:
    from app.services.drive_account_roles import get_account_role, is_non_ingest_role

    active_rows = (
        db.execute(
            select(DriveAccount)
            .where(DriveAccount.enabled.is_(True), DriveAccount.drive_type == drive_type, DriveAccount.runtime_status == "active")
            .order_by(DriveAccount.is_default.desc(), DriveAccount.id.asc())
        )
        .scalars()
        .all()
    )
    for row in active_rows:
        if not is_non_ingest_role(get_account_role(row)):
            return row.name
    fallback_rows = (
        db.execute(
            select(DriveAccount)
            .where(DriveAccount.enabled.is_(True), DriveAccount.drive_type == drive_type)
            .order_by(DriveAccount.is_default.desc(), DriveAccount.id.asc())
        )
        .scalars()
        .all()
    )
    for row in fallback_rows:
        if not is_non_ingest_role(get_account_role(row)):
            return row.name
    return None


def pick_any_default_account(db: Session) -> DriveAccount | None:
    from app.services.drive_account_roles import get_account_role, is_non_ingest_role

    active_rows = (
        db.execute(
            select(DriveAccount)
            .where(DriveAccount.enabled.is_(True), DriveAccount.runtime_status == "active")
            .order_by(DriveAccount.is_default.desc(), DriveAccount.id.asc())
        )
        .scalars()
        .all()
    )
    for row in active_rows:
        if not is_non_ingest_role(get_account_role(row)):
            return row
    fallback_rows = (
        db.execute(select(DriveAccount).where(DriveAccount.enabled.is_(True)).order_by(DriveAccount.is_default.desc(), DriveAccount.id.asc()))
        .scalars()
        .all()
    )
    for row in fallback_rows:
        if not is_non_ingest_role(get_account_role(row)):
            return row
    return None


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
    include_run_log: bool = False, output_model=TaskOut,
) -> list[TaskOut]:
    items = list_tasks_recent_executions(
        db,
        limit=executions_limit,
        page=page,
        page_size=page_size,
        q=q,
        enabled=enabled,
        include_run_log=include_run_log,
    )
    tmdb_status_map = load_tmdb_status_map(db, items)
    tmdb_payload_map = load_tmdb_payload_map(db, items)
    snapshot_map = load_savepath_snapshot_map(db, items)
    sync_task_uids_map = load_sync_task_uids_map(db, items)
    # Every TV task needs the same read-only evidence, even with no TMDB row.
    library_eps_map = load_library_eps_map(db, items, tmdb_payload_map)
    return [
        task_out(
            db,
            item,
            tmdb_status_map=tmdb_status_map,
            tmdb_payload_map=tmdb_payload_map,
            snapshot_map=snapshot_map,
            sync_task_uids_map=sync_task_uids_map,
            library_eps_map=library_eps_map, output_model=output_model,
            include_run_log=include_run_log,
        )
        for item in items
    ]


def fetch_task_suggestions_view(
    db: Session | None,
    *,
    q: str,
    d: int,
    drive_type: str,
    drive_types: str,
    sources: str,
    refresh: bool,
    force: bool,
    tmdb_id: int | None = None,
    media_type: str = "",
    season: int | None = None,
    cancel_event=None,
) -> TaskSuggestionListOut:
    try:
        dt = str(drive_type or "").strip() or None
        dts = str(drive_types or "").strip() or None
        src = str(sources or "").strip() or None
        mt = str(media_type or "").strip().lower() or None
        items, changed, msg = fetch_task_suggestions(
            db,
            keyword=q,
            deep=d,
            drive_type=dt,
            drive_types=dts,
            sources=src,
            refresh=refresh,
            force=force,
            tmdb_id=tmdb_id,
            media_type=mt,
            season=season, cancel_event=cancel_event,
        )
        if changed and db is not None:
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
            task_obj = db.get(Task, mid, populate_existing=True, with_for_update=True)
            if not task_obj or not task_obj.enabled:
                continue
            completed, _reason = evaluate_drama_task_completed(db, task_obj, for_write=True)
            if not completed:
                continue
            eligible_ids.append(mid)
            del_ok, _del_reason = maybe_auto_delete_completed_drama_task(
                db,
                mid,
                execution=None,
                trigger="stop_completed",
            )
            if del_ok:
                deleted += 1
            else:
                remaining_to_stop.append(mid)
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
    items = db.execute(select(Task.id, Task.task_uid, Task.taskname, Task.account_name, Task.shareurl, Task.savepath)
                       .where(Task.task_type == "drama").order_by(Task.id.desc())).all()
    db.commit()
    checked = len(items)
    if not items:
        return SavepathSnapshotSyncOut(checked=0, synced=0, skipped=0, failed=0, items=[])

    from app.services.drive_browse import resolve_directory_account, resolve_directory_adapter

    manager = DatabaseAccountManager(db)
    synced = skipped = failed = 0
    out_items: list[SavepathSnapshotSyncItemOut] = []
    for task in items:
        ok = False
        msg = None
        try:
            account = resolve_directory_account(db, task.account_name, task.shareurl)
            adapter = resolve_directory_adapter(db, account, manager=manager)
            name, aid = account.name, account.id
            db.commit()
            row = capture_and_upsert_snapshot(db, task_uid=task.task_uid, savepath=task.savepath,
                                              adapter=adapter, account_name=name, expected_account_id=aid)
            db.commit()
            if row is None:
                msg = "快照生成失败"
                skipped += 1
            else:
                ok = True
                synced += 1
        except Exception as exc:
            db.rollback()
            msg = str(exc) or type(exc).__name__
            failed += 1

        if not ok:
            from app.services.operation_logs import write_operation_log
            write_operation_log(db, module="drama", action="savepath_scan", status="failed", trigger="manual",
                                target_type="task", target_id=str(task.id), summary="转存目录扫描失败，保留历史快照")
            db.commit()
        if len(out_items) < 50:
            out_items.append(
                SavepathSnapshotSyncItemOut(task_id=task.id, task_uid=task.task_uid, taskname=task.taskname,
                                            ok=ok, message=msg)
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
    if isinstance(orig_extra, dict):
        for rt_key in (
            "submitted_magnet_hashes",
            "last_caught_up_probe_at",
            "pending_episode_share_queue",
            "gap_fill_v1",
            "active_link_episode_hint",
        ):
            orig_extra.pop(rt_key, None)
        if isinstance(orig_extra.get("auto_search"), dict):
            cleaned_as = dict(orig_extra["auto_search"])
            for as_rt_key in (
                "last_auto_search_at",
                "last_caught_up_probe_at",
                "last_switch_diff",
                "last_rollback",
                "last_search_reason",
                "pending_initial_search",
            ):
                cleaned_as.pop(as_rt_key, None)
            orig_extra["auto_search"] = cleaned_as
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
    from app.services.drama_share_expiry import redact_share_url_for_log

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
    # 严禁复用旧 extra/auto_cfg 覆写 extra_json：重新读取最新 extra_json 保留递增后的 binding_version
    fresh_extra = json.loads(task.extra_json) if getattr(task, "extra_json", None) else {}
    if not isinstance(fresh_extra, dict):
        fresh_extra = {}
    fresh_auto = dict(fresh_extra.get("auto_search") or {}) if isinstance(fresh_extra.get("auto_search"), dict) else {}
    cur_red = redact_share_url_for_log(current_url)
    tgt_red = redact_share_url_for_log(target_url)
    fresh_auto["last_rollback"] = {
        "from_url_redacted": cur_red,
        "to_url_redacted": tgt_red,
        "rolled_back_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    fresh_extra["auto_search"] = fresh_auto
    task.extra_json = json.dumps(fresh_extra, ensure_ascii=False)
    audit.write_audit_log(
        db,
        actor_user_id=actor_user_id,
        action="task.shareurl_rollback",
        target_type="task",
        target_id=str(task_id),
        ip=client_ip,
        user_agent=user_agent,
        success=True,
        detail=f"回滚主链接：{cur_red} -> {tgt_red}",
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
        summary=f"手动回滚主链接至 {tgt_red}",
        detail={"from_url_redacted": cur_red, "to_url_redacted": tgt_red},
    )
    db.commit()
    db.refresh(task)
    return task_out(db, task)


def verify_manual_drama_share_switch(
    db: Session,
    task: Task,
    url: str,
    *,
    expected_binding_version: int | None = None,
    manual_override_work: bool = False,
    learn_alias: bool = False,
) -> None:
    """门③ 手动选源统一保护入口：追剧任务手动激活/替换主链前必须过身份核验与版本锁。"""
    from app.schemas.task_browse import SharePreviewBatchIn
    from app.services import drama_share_repair_gates as repair_gates
    from app.services.drama_content_guard import work_year
    from app.services.tmdb_cache import get_tmdb_detail_cached
    from app.services.resource_share_identity import extract_explicit_target_season
    from app.services.share_preview_batch import preview_share_batch
    from app.services.title_match import parse_title

    snapshot = repair_gates.capture_binding_snapshot(task)
    if expected_binding_version is not None and int(expected_binding_version) != snapshot.binding_version:
        raise bad_request("TASK_SHAREURL_INVALID", "任务分享链接已被其他操作更新，请刷新后重试")
    if str(getattr(task, "task_type", "") or "").strip().lower() != "drama":
        return

    media_type = str(getattr(task, "tmdb_media_type", "") or "tv").strip().lower() or "tv"
    expected_season = (
        repair_gates.resolve_effective_target_season(task, extract_explicit_target_season(task))
        if media_type != "movie"
        else None
    )
    out, _changed = preview_share_batch(
        db, SharePreviewBatchIn(shareurls=[url], account_name=str(getattr(task, "account_name", "") or "").strip() or None),
    )
    preview = next((row for row in (out.items or []) if str(getattr(row, "shareurl", "") or "").strip() == url), None)
    from app.services.share_preview_outcome import ZERO_VIDEO_MESSAGE, is_confirmed_zero_video_preview

    if preview is not None and is_confirmed_zero_video_preview(preview):
        raise bad_request("TASK_SHAREURL_NO_VIDEO", ZERO_VIDEO_MESSAGE)

    cand_season: int | None = None
    cand_episode: int | None = None
    if preview is not None:
        latest = getattr(preview, "latest_video", None)
        if latest is not None:
            cand_season = getattr(latest, "season", None) if not isinstance(latest, dict) else latest.get("season")
            cand_episode = getattr(latest, "episode", None) if not isinstance(latest, dict) else latest.get("episode")
            lname = str((getattr(latest, "name", None) if not isinstance(latest, dict) else latest.get("name")) or "").strip()
            if lname and (cand_season is None or cand_episode is None):
                pt = parse_title(lname)
                cand_season = cand_season if cand_season is not None else pt.season
                cand_episode = cand_episode if cand_episode is not None else pt.episode

    detail = None
    if key := tmdb_cache_key(task):
        detail = load_tmdb_payload_map(db, [task]).get(key)
        if not work_year(detail):
            _, fetched, _, _, _ = get_tmdb_detail_cached(db, media_type=media_type, tmdb_id=key[1], read_only=True)
            detail = fetched or detail
    tmdb_names = [str((detail or {}).get(field) or "").strip()
                  for field in ("title", "name", "original_title", "original_name")]
    tmdb_names.append(str(getattr(task, "title", "") or "").strip())
    tmdb_names.append(str(getattr(task, "taskname", "") or "").strip())
    tmdb_names = list(dict.fromkeys(n for n in tmdb_names if n))
    ok_manual, reason_code, id_res = repair_gates.verify_manual_candidate_selection(
        db,
        task,
        shareurl=url,
        preview=preview,
        tmdb_names=tmdb_names,
        expected_season=expected_season,
        candidate_season=cand_season,
        candidate_episode=cand_episode,
        snapshot=snapshot,
        tmdb_detail=detail,
        manual_override_work=manual_override_work, learn_alias=learn_alias,
        suggestion_title=str(getattr(task, "taskname", "") or ""),
    )
    if not ok_manual:
        msg = (id_res.reason_message if id_res is not None else None) or reason_code
        raise bad_request("TASK_SHAREURL_INVALID", f"手动切换主链接未通过身份与版本保护校验：{msg}")


def activate_task_shareurl_checked(
    db: Session,
    *,
    task_id: int,
    shareurl: str,
    actor_user_id: int,
    client_ip: str | None,
    user_agent: str | None,
    expected_binding_version: int | None = None,
    manual_override_work: bool = False,
    learn_alias: bool = False,
) -> TaskOut:
    """手动激活任务备用链接为活跃主链：强制校验身份与版本锁并脱敏审计日志。"""
    from app.services.drama_share_expiry import redact_share_url_for_log
    from app.services.task_share_links import promote_link

    task = get_task(db, task_id)
    url = str(shareurl or "").strip()
    known = {x["url"] for x in load_share_links(task)}
    if url not in known:
        raise bad_request("TASK_SHAREURL_NOT_IN_LIST", "指定链接不在任务的分享链接列表中")
    verify_manual_drama_share_switch(db, task, url, expected_binding_version=expected_binding_version,
                                    manual_override_work=manual_override_work, learn_alias=learn_alias)
    if not promote_link(db, task_id, url, source="manual"):
        raise bad_request("TASK_SHAREURL_NOT_IN_LIST", "任务的分享链接列表已更新，请刷新后重试")
    audit.write_audit_log(
        db,
        actor_user_id=actor_user_id,
        action="task.shareurl_switch",
        target_type="task",
        target_id=str(task_id),
        ip=client_ip,
        user_agent=user_agent,
        success=True,
        detail=f"手动切换主链接：{redact_share_url_for_log(url)}",
    )
    db.commit()
    db.refresh(task)
    return task_out(db, task)


def mkdir_for_task_drive(db: Session, payload: DriveMkdirIn) -> DriveMkdirOut:
    from app.services.drive_browse import drive_response_ok, resolve_directory_account, resolve_directory_adapter

    if not str(payload.account_name or "").strip() and not payload.shareurl:
        raise bad_request("TASK_ACCOUNT_REQUIRED", "请选择网盘账号或填写分享链接。")
    account = resolve_directory_account(db, payload.account_name, payload.shareurl)
    adapter = resolve_directory_adapter(db, account)
    response = adapter.mkdir(payload.dir_path)
    if not drive_response_ok(response):
        raise bad_request("DRIVE_ACCOUNT_UNAVAILABLE", "创建网盘目录失败，请检查登录状态、路径和写入权限。")
    return DriveMkdirOut(account_name=account.name, dir_path=payload.dir_path, response=response)


def _summary_episode_progress(prog: dict[str, Any], payload: dict | None) -> dict[str, Any]:
    """汇总只展示当前季的集号；任务完结判定仍使用原始全任务覆盖数据。"""
    from app.services.drama_start_anchor import positive

    if not prog["is_series"]:
        return dict(progress_state="not_applicable", needs_verify=False, saved_episodes=0,
                    saved_episode_numbers=[], missing_episodes=[], missing_count=0,
                    total_episodes=0, total_source=prog["total_source"], progress_percent=None)

    evidence = prog.get("progress_evidence") or {}
    verified = bool(prog.get("slots_verified"))
    state = evidence.get("state") or ("verified" if verified else "unverified")
    unverified_files = not verified and prog["saved_files_count"] > 0
    if unverified_files and not prog["saved_episodes"]:
        state = "conflict"
    needs_verify = unverified_files or state in {"conflict", "unverified", "pending", "anchor_pending"}
    if state == "unknown" and not evidence.get("display_only"):
        needs_verify = True

    # 分集组有独立的季和集号，不能套用原播出顺序的 TMDB 总数。
    details = prog.get("_group_details") or payload or {}
    active = prog.get("active_season") or evidence.get("saved_season") or 1
    seasons = {positive(s.get("season_number")): s for s in details.get("seasons") or ()
               if isinstance(s, dict) and positive(s.get("season_number"))}
    full = {positive(s.get("season_number")): s for s in details.get("seasons_full") or ()
            if isinstance(s, dict) and positive(s.get("season_number"))}
    season = full.get(active) or seasons.get(active, {})
    numbers = {positive(ep.get("episode_number")) for ep in season.get("episodes") or () if isinstance(ep, dict)}
    numbers.discard(0)
    count = (positive(seasons.get(active, {}).get("episode_count"))
             or positive(season.get("episode_count")) or len(numbers))
    total = positive(prog["total_episodes"])
    source = prog["total_source"]
    saved = prog["saved_episodes"]
    saved_numbers = set(prog["saved_episode_numbers"])
    if count and source in {"tmdb", "tmdb_season", "episode_group", "unknown", "extra"}:
        if source != "episode_group":
            source = "tmdb_season"
        total = count
        saved = len(saved_numbers)
    elif source in {"tmdb", "episode_group", "extra"} and (
        (source == "tmdb" and (active > 1 or positive(details.get("number_of_seasons")) > 1))
        or (seasons.keys() | full.keys()) - {active}
        or any(sn != active for sn, _ in prog.get("saved_season_episodes", ()))
    ):
        # 没有本季分母时保留全剧统计，不将本季缺集拼到全剧总数上。
        needs_verify = True

    # 证据层已处理播出日期、起追点和快照。空列表同样是有效结论。
    missing = []
    if evidence.get("saved_season") not in (None, active) or (numbers and len(numbers) != total):
        needs_verify = True
    if not needs_verify and total:
        gaps = evidence.get("missing_episodes", prog["missing_episodes"]) or ()
        universe = numbers or range(1, total + 1)
        missing = sorted(ep for ep in set(gaps) - saved_numbers if ep in universe)[:200]
    return dict(progress_state=state, needs_verify=needs_verify, saved_episodes=saved,
                saved_episode_numbers=sorted(saved_numbers), missing_episodes=missing, missing_count=len(missing),
                total_episodes=total, total_source=source,
                progress_percent=min(100, round(100 * saved / total)) if total and not needs_verify else None)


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

    extra_map_all: dict[int, dict[str, Any]] = {}
    for t in all_tasks:
        tid = int(getattr(t, "id", 0) or 0)
        if getattr(t, "extra_json", None):
            try:
                parsed = json.loads(t.extra_json)
                if isinstance(parsed, dict):
                    extra_map_all[tid] = parsed
            except Exception as extra_exc:
                logger.debug("parse extra_json failed task_id=%s: %s", tid, extra_exc)
    from app.services.drama_gap_fill_library import build_gap_fill_batch_context
    gap_fill_batch_ctx = build_gap_fill_batch_context(db, all_tasks) if all_tasks else None
    prog_by_task_id = resolve_tasks_library_progress_batch(
        db, all_tasks, merged_payload_map, extra_map_all, batch_context=gap_fill_batch_ctx,
    )
    from app.services.drama_progress_card import progress_cards
    cards = progress_cards(db, all_tasks, load_savepath_snapshot_map(db, all_tasks), prog_by_task_id)

    from app.services.drama_quality_policy import (
        normalize_quality_state,
        prune_quality_state,
        resolve_effective_quality_policy,
    )
    from app.services.system_settings import get_drama_quality_policy

    from app.services.drama_gap_fill_runtime import compact_gap_fill_progress_card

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

        extra: dict[str, Any] = extra_map_all.get(int(getattr(t, "id", 0) or 0), {})

        prog = prog_by_task_id.get(int(getattr(t, "id", 0) or 0)) or compute_task_library_progress(
            task=t,
            tmdb_payload=tmdb_payload if isinstance(tmdb_payload, dict) else None,
            extra=extra,
            video_rows=[],
            acc_id_by_name={},
        )
        episode_progress = _summary_episode_progress(prog, tmdb_payload)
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
            is_ended = bool(not episode_progress["needs_verify"] and prog.get("slots_verified")
                            and saved_eps > 0 and not missing_eps
                            and (tot_eps <= 0 or saved_eps >= tot_eps))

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
                **cards[t.id],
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
                **episode_progress,
                "saved_files_count": saved_files,
                "slots_verified": bool(prog.get("slots_verified")),
                "physical_files": prog.get("physical_files"),
                "logical_versions": prog.get("logical_versions"),
                "verified_coverage": prog.get("verified_coverage", 0),
                "variant_counts": prog["variant_counts"],
                "last_run_status": getattr(recent, "status", None) if recent else None,
                "last_run_at": recent.started_at.isoformat() if (recent and recent.started_at) else None,
                "last_run_message": (getattr(recent, "message", None) or "")[:200] if recent else "",
                "quality_policy_enabled": bool(eff_qp.enabled),
                "quality_mode": eff_qp.mode if eff_qp.enabled else "fast",
                "pending_wait_count": pending_wait_count,
                "upgraded_count": upgraded_count,
                "high_quality_unavailable_hint": hq_unavailable_hint,
                "gap_fill": compact_gap_fill_progress_card(db, t, tmdb_payload, batch_context=gap_fill_batch_ctx),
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
    from app.services.drama_linked_pipeline import resolve_drama_linked_account_id, run_drama_linked_pipeline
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
        is_drama = str(getattr(task, "task_type", "") or "").strip().lower() in ("drama", "generic", "")
        drama_uid = str(getattr(task, "task_uid", "") or "").strip() or f"task-{int(task_id)}"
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
    resolved_savepath = str(
        (getattr(execution, "_runtime_task_data", None) or {}).get("savepath") or ""
    ).strip() or task_savepath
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
        if should_link:
            linked_account_id = resolve_drama_linked_account_id(
                db,
                task=fresh if fresh is not None else task,
                execution=execution,
            )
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
        if linked_triggered:
            msg = f"{msg}；已加入目录缓存刷新、STRM 与媒体库刷新队列"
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
