from __future__ import annotations

import json
import logging
import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.core.errors import bad_request, conflict, not_found
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.extensions.runtime.task_executor import TaskExecutor
from app.models.sync_task import SyncTask
from app.models.sync_task_drama_link import SyncTaskDramaLink
from app.models.task import Task
from app.models.task_execution import TaskExecution
from app.services.task_share_links import load_share_links, sanitize_shareurl, set_share_links_from_urls

logger = logging.getLogger(__name__)


def _normalize_shareurls(value: list[str] | None) -> list[str]:
    urls = [sanitize_shareurl(x) for x in (value or [])]
    return list(dict.fromkeys(x for x in urls if x))


def _normalize_uids(value: list[str] | None) -> list[str]:
    if not value:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for raw in value:
        uid = str(raw or "").strip()
        if not uid or uid in seen:
            continue
        seen.add(uid)
        out.append(uid)
    return out


def _validate_sync_task_uids(db: Session, uids: list[str]) -> None:
    if not uids:
        return
    rows = db.execute(select(SyncTask.uid).where(SyncTask.uid.in_(uids))).scalars().all()
    existing = {str(x) for x in rows if x}
    missing = [uid for uid in uids if uid not in existing]
    if missing:
        raise bad_request("TASK_SYNC_TASK_NOT_FOUND", "关联同步任务不存在", detail=",".join(missing[:20]))


def _replace_sync_links_for_drama(db: Session, *, task_uid: str, sync_task_uids: list[str] | None) -> None:
    uids = _normalize_uids(sync_task_uids)
    if uids:
        existing_sync = {
            str(x)
            for x in db.execute(select(SyncTask.uid).where(SyncTask.uid.in_(uids))).scalars().all()
            if x
        }
        missing = [uid for uid in uids if uid not in existing_sync]
        if missing:
            current_linked = {
                str(x)
                for x in db.execute(
                    select(SyncTaskDramaLink.sync_task_uid).where(SyncTaskDramaLink.task_uid == str(task_uid))
                )
                .scalars()
                .all()
                if x
            }
            # 仅放行并自动剔除历史已挂在该追剧任务上的孤儿 UID，新传入的不存在伪造 UID 仍严格 400 拒绝
            truly_invalid = [uid for uid in missing if uid not in current_linked]
            if truly_invalid:
                raise bad_request("TASK_SYNC_TASK_NOT_FOUND", "关联同步任务不存在", detail=",".join(truly_invalid[:20]))
            uids = [uid for uid in uids if uid in existing_sync]
    db.query(SyncTaskDramaLink).filter(SyncTaskDramaLink.task_uid == str(task_uid)).delete(synchronize_session=False)
    if uids:
        db.add_all([SyncTaskDramaLink(sync_task_uid=str(uid), task_uid=str(task_uid), sort_order=idx) for idx, uid in enumerate(uids)])
    db.flush()


def list_tasks(db: Session) -> list[Task]:
    return db.execute(select(Task).options(selectinload(Task.executions)).order_by(Task.id.desc())).scalars().all()


def list_tasks_recent_executions(
    db: Session,
    *,
    limit: int = 3,
    page: int | None = None,
    page_size: int | None = None,
    q: str | None = None,
    enabled: bool | None = None,
) -> list[Task]:
    stmt = select(Task)
    if q and str(q).strip():
        like = f"%{str(q).strip()}%"
        stmt = stmt.where((Task.taskname.like(like)) | (Task.savepath.like(like)))
    if enabled is not None:
        stmt = stmt.where(Task.enabled.is_(bool(enabled)))
    stmt = stmt.order_by(Task.id.desc())
    if page is not None and page_size is not None:
        safe_page = max(1, int(page))
        safe_size = max(1, min(int(page_size), 200))
        stmt = stmt.offset((safe_page - 1) * safe_size).limit(safe_size)
    tasks = db.execute(stmt).scalars().all()
    if not tasks:
        return []

    task_ids = [int(getattr(t, "id", 0) or 0) for t in tasks]
    task_ids = [tid for tid in task_ids if tid > 0]
    if not task_ids or limit <= 0:
        for t in tasks:
            t.executions = []
        return tasks

    rn = (
        select(
            TaskExecution.id.label("id"),
            TaskExecution.task_id.label("task_id"),
            func.row_number()
            .over(partition_by=TaskExecution.task_id, order_by=TaskExecution.started_at.desc())
            .label("rn"),
        )
        .where(TaskExecution.task_id.in_(task_ids))
        .subquery()
    )
    recent_ids = (
        db.execute(select(rn.c.id).where(rn.c.rn <= limit))
        .scalars()
        .all()
    )

    exec_map: dict[int, list[TaskExecution]] = {tid: [] for tid in task_ids}
    if recent_ids:
        executions = (
            db.execute(
                select(TaskExecution)
                .where(TaskExecution.id.in_(recent_ids))
                .order_by(TaskExecution.task_id.asc(), TaskExecution.started_at.desc())
            )
            .scalars()
            .all()
        )
        for ex in executions:
            tid = int(getattr(ex, "task_id", 0) or 0)
            if tid in exec_map:
                exec_map[tid].append(ex)

    for t in tasks:
        tid = int(getattr(t, "id", 0) or 0)
        t.executions = exec_map.get(tid, [])

    return tasks



def get_task(db: Session, task_id: int) -> Task:
    task = db.execute(select(Task).options(selectinload(Task.executions)).where(Task.id == task_id)).scalars().first()
    if task is None:
        raise not_found('TASK_NOT_FOUND', '任务不存在')
    return task


def list_task_executions(db: Session, task_id: int, *, limit: int = 20) -> list[TaskExecution]:
    """按开始时间倒序返回单个追剧任务的近期执行记录（v2.41.5 卡片追剧日志弹窗）。"""
    exists = db.execute(select(Task.id).where(Task.id == task_id)).scalar_one_or_none()
    if exists is None:
        raise not_found('TASK_NOT_FOUND', '任务不存在')
    eff_limit = max(1, min(int(limit or 20), 50))
    return list(
        db.execute(
            select(TaskExecution)
            .where(TaskExecution.task_id == task_id)
            .order_by(TaskExecution.started_at.desc(), TaskExecution.id.desc())
            .limit(eff_limit)
        )
        .scalars()
        .all()
    )


def _validate_task_regex_field(field_name: str, value: Any) -> None:
    """R2-83: 任务保存时拦截 ReDoS 高危正则（允许 $MAGIC$ 魔法变量占位符）。"""
    text = str(value or "").strip()
    if not text or (text.startswith("$") and text.endswith("$")):
        return
    from app.core.net_safety import validate_safe_regex

    try:
        validate_safe_regex(text, max_length=512)
    except ValueError as exc:
        raise bad_request("REGEX_UNSAFE", f"{field_name} 正则表达式不安全：{exc}")


def _sanitize_task_extra_filters(extra: dict[str, Any]) -> dict[str, Any]:
    """规范化追剧任务 extra.exclude_keywords 并严格校验 extra.tmdb_season_skip_unmatched 为 bool。"""
    cleaned = dict(extra or {})
    if "exclude_keywords" in cleaned:
        from app.services.monitor_organize.episode_seq import normalize_exclude_keywords

        cleaned["exclude_keywords"] = normalize_exclude_keywords(cleaned.get("exclude_keywords"))
    if "tmdb_season_skip_unmatched" in cleaned:
        raw_skip = cleaned.get("tmdb_season_skip_unmatched")
        if raw_skip is None:
            cleaned["tmdb_season_skip_unmatched"] = False
        elif not isinstance(raw_skip, bool):
            raise bad_request("VALIDATION_ERROR", "tmdb_season_skip_unmatched 必须为布尔值")
    return cleaned


def create_task(db: Session, **payload) -> Task:
    _validate_task_regex_field("pattern", payload.get("pattern"))
    _validate_task_regex_field("update_subdir", payload.get("update_subdir"))
    task_type = str(payload.get("task_type") or "drama").strip().lower() or "drama"
    force = bool(payload.pop("force", False))
    shareurls = _normalize_shareurls(payload.get("shareurls"))
    if shareurls:
        if task_type != "drama" and len(shareurls) > 1:
            raise bad_request("TASK_SHAREURLS_NOT_ALLOWED", "仅追剧任务支持多个分享链接")
        payload["shareurl"] = shareurls[0]
    shareurl_clean = sanitize_shareurl(payload.get("shareurl"))
    payload["shareurl"] = shareurl_clean
    extra = _sanitize_task_extra_filters(dict(payload.get('extra') or {}))
    if shareurl_clean:
        if task_type == "offline":
            from app.services.offline_downloads import validate_offline_url

            shareurl_clean = validate_offline_url(
                db,
                shareurl_clean,
                account_name=(str(payload.get("account_name") or "").strip() or None),
            )
            payload["shareurl"] = shareurl_clean
        else:
            drive_type = AdapterRegistry.detect_drive_type(shareurl_clean)
            if drive_type is None:
                raise bad_request('TASK_SHAREURL_INVALID', '无法识别的网盘分享链接')
            if drive_type == "magnet":
                raise bad_request('TASK_SHAREURL_INVALID', '磁力链接仅支持离线下载任务（task_type=offline）')
    else:
        # F-073: 追剧任务允许零链接创建，自动开启任务级自动搜源并在创建后异步回填链接
        # T10: 模板实例化生成的未启用草稿（force=True 且 enabled=False）允许先空链接占位，后续补填
        if task_type != "drama":
            if not (force and not bool(payload.get("enabled", True))):
                raise bad_request('TASK_SHAREURL_INVALID', '非追剧任务必须填写有效的网盘分享链接')
        else:
            auto_search_cfg = extra.get("auto_search")
            if not isinstance(auto_search_cfg, dict):
                auto_search_cfg = {}
            else:
                auto_search_cfg = dict(auto_search_cfg)
            auto_search_cfg["enabled"] = True
            auto_search_cfg.setdefault("trigger", "both")
            auto_search_cfg.setdefault("keep_manual", True)
            auto_search_cfg["pending_initial_search"] = True
            extra["auto_search"] = auto_search_cfg
    # R2-50: 同 (shareurl, task_type) 查重守卫，避免重复建任务产生双份转存；force=true 显式放行
    if not force and shareurl_clean:
        dup_task = (
            db.execute(
                select(Task).where(
                    Task.shareurl == shareurl_clean,
                    Task.task_type == task_type,
                )
            )
            .scalars()
            .first()
        )
        if dup_task is not None:
            raise conflict(
                "TASK_DUPLICATE_SHAREURL",
                f"已存在相同链接的任务「{dup_task.taskname}」（ID #{dup_task.id}）",
                detail=json.dumps({"id": int(dup_task.id), "taskname": dup_task.taskname}, ensure_ascii=False),
            )
    tmdb_media_type = payload.get("tmdb_media_type")
    if tmdb_media_type is not None:
        tmdb_media_type = str(tmdb_media_type).strip().lower() or None
        if tmdb_media_type is not None and tmdb_media_type not in ("movie", "tv"):
            raise bad_request("TASK_TMDB_MEDIA_TYPE_INVALID", "无效的 TMDB 类型")
    tmdb_id = payload.get("tmdb_id")
    if tmdb_id is not None:
        try:
            tmdb_id = int(tmdb_id)
        except Exception:
            raise bad_request("TASK_TMDB_ID_INVALID", "无效的 TMDB ID")
        if tmdb_id <= 0:
            raise bad_request("TASK_TMDB_ID_INVALID", "无效的 TMDB ID")
    if (
        str(payload.get('task_type') or 'generic') == 'drama'
        and tmdb_id
        and tmdb_media_type == 'tv'
        and 'runweek_mode' not in extra
        and not extra.get('runweek')
    ):
        extra['runweek_mode'] = 'auto'
        extra.setdefault('runweek', [])
    task = Task(
        task_uid=payload.get('task_uid') or uuid.uuid4().hex,
        task_type=payload.get('task_type') or 'generic',
        taskname=payload['taskname'],
        shareurl=payload['shareurl'],
        savepath=payload['savepath'],
        pattern=payload.get('pattern'),
        replace=payload.get('replace'),
        enddate=payload.get('enddate'),
        ignore_extension=payload.get('ignore_extension', False),
        sort_index=payload.get('sort_index'),
        startfid=payload.get('startfid'),
        account_name=payload.get('account_name'),
        update_subdir=payload.get('update_subdir'),
        tmdb_id=tmdb_id,
        tmdb_media_type=tmdb_media_type,
        enabled=payload.get('enabled', True),
        addition_json=json.dumps(payload.get('addition') or {}, ensure_ascii=False),
        extra_json=json.dumps(extra, ensure_ascii=False),
    )
    db.add(task)
    db.flush()
    if shareurls:
        set_share_links_from_urls(db, task, shareurls)
    sync_task_uids = payload.get("sync_task_uids")
    if str(getattr(task, "task_type", "") or "") == "drama":
        if sync_task_uids is not None:
            _replace_sync_links_for_drama(db, task_uid=str(task.task_uid), sync_task_uids=sync_task_uids)
    else:
        if _normalize_uids(sync_task_uids):
            raise bad_request("TASK_SYNC_LINK_NOT_ALLOWED", "仅追剧任务可关联同步任务")
    return task


def update_task(db: Session, task_id: int, **payload) -> Task:
    task = get_task(db, task_id)
    sync_task_uids_present = "sync_task_uids" in payload
    sync_task_uids = payload.get("sync_task_uids") if sync_task_uids_present else None
    shareurls = _normalize_shareurls(payload.get("shareurls")) if payload.get("shareurls") is not None else None
    task.shareurl_ban = None
    old_shareurl = str(getattr(task, "shareurl", "") or "").strip()
    old_savepath = str(getattr(task, "savepath", "") or "").strip().rstrip("/")
    clearable_fields = {'pattern', 'replace', 'enddate', 'sort_index', 'startfid', 'account_name', 'update_subdir', 'tmdb_id', 'tmdb_media_type'}
    for key in [
        'task_type',
        'taskname',
        'shareurl',
        'savepath',
        'pattern',
        'replace',
        'enddate',
        'ignore_extension',
        'sort_index',
        'startfid',
        'account_name',
        'update_subdir',
        'tmdb_id',
        'tmdb_media_type',
        'enabled',
    ]:
        if key not in payload:
            continue
        if key in clearable_fields:
            value = payload[key]
            if key == "tmdb_media_type":
                if isinstance(value, str) and not value.strip():
                    value = None
                if value is not None:
                    value = str(value).strip().lower() or None
                if value is not None and value not in ("movie", "tv"):
                    raise bad_request("TASK_TMDB_MEDIA_TYPE_INVALID", "无效的 TMDB 类型")
            if key == "tmdb_id":
                if value in ("", 0):
                    value = None
                if value is not None:
                    try:
                        value = int(value)
                    except Exception:
                        raise bad_request("TASK_TMDB_ID_INVALID", "无效的 TMDB ID")
                    if value <= 0:
                        raise bad_request("TASK_TMDB_ID_INVALID", "无效的 TMDB ID")
            if isinstance(value, str) and not value.strip():
                value = None
            if key in ("pattern", "update_subdir") and value is not None:
                _validate_task_regex_field(key, value)
            setattr(task, key, value)
            continue
        if payload[key] is not None:
            if key == "shareurl":
                val = sanitize_shareurl(payload[key])
                if val and not str(val).lower().startswith(("http://", "https://", "magnet:")):
                    raise bad_request("TASK_SHAREURL_INVALID", "分享链接仅支持 http://、https:// 或 magnet: 协议")
            else:
                val = payload[key]
            setattr(task, key, val)
    if payload.get('addition') is not None:
        task.addition_json = json.dumps(payload['addition'], ensure_ascii=False)
    if payload.get('extra') is not None:
        cleaned_extra = _sanitize_task_extra_filters(dict(payload['extra']))
        task.extra_json = json.dumps(cleaned_extra, ensure_ascii=False)
    # R2-129: savepath 变更后必须清除真正的 transferred_history_json 列、旧 addition 残渣与目录快照，
    # 避免新落点目录重跑仍被旧目录的已转存历史跳过导致「无可转存文件」且不建新目录
    new_savepath = str(getattr(task, "savepath", "") or "").strip().rstrip("/")
    if "savepath" in payload and new_savepath != old_savepath:
        task.transferred_history_json = None
        try:
            add_data = json.loads(task.addition_json) if task.addition_json else {}
            if isinstance(add_data, dict) and "transferred_history" in add_data:
                add_data.pop("transferred_history", None)
                task.addition_json = json.dumps(add_data, ensure_ascii=False)
        except Exception as exc:
            logger.debug("savepath 变更清理 addition.transferred_history 失败 task_id=%s err=%s", task.id, exc)
        try:
            from sqlalchemy import delete as sa_delete
            from app.models.task_savepath_snapshot import TaskSavepathSnapshot

            if getattr(task, "task_uid", None):
                db.execute(sa_delete(TaskSavepathSnapshot).where(TaskSavepathSnapshot.task_uid == str(task.task_uid)))
        except Exception as exc:
            logger.debug("savepath 变更清理 TaskSavepathSnapshot 失败 task_id=%s err=%s", task.id, exc)
    if "shareurl" in payload:
        new_shareurl = str(getattr(task, "shareurl", "") or "").strip()
        if new_shareurl and new_shareurl != old_shareurl:
            task.shareurl_ban = None

    if shareurls is not None:
        if not shareurls:
            is_drama = str(getattr(task, "task_type", "") or "") == "drama"
            cur_extra = json.loads(task.extra_json) if getattr(task, "extra_json", None) else {}
            auto_enabled = bool((cur_extra.get("auto_search") or {}).get("enabled")) if isinstance(cur_extra, dict) else False
            if not (is_drama and auto_enabled):
                raise bad_request("TASK_SHAREURLS_EMPTY", "分享链接列表不能为空")
        else:
            if str(getattr(task, "task_type", "") or "") != "drama" and len(shareurls) > 1:
                raise bad_request("TASK_SHAREURLS_NOT_ALLOWED", "仅追剧任务支持多个分享链接")
            set_share_links_from_urls(db, task, shareurls)
    elif "shareurl" in payload and str(getattr(task, "task_type", "") or "") == "drama":
        active = str(getattr(task, "shareurl", "") or "").strip()
        if active:
            # F-066: 放开跨网盘备用链接，更新主链接时不再静默丢弃其他网盘的备用链接
            existing = [x["url"] for x in load_share_links(task)]
            kept = [u for u in existing if u != active]
            set_share_links_from_urls(db, task, [active] + kept)

    if "task_type" in payload and str(getattr(task, "task_type", "") or "") != "drama":
        db.query(SyncTaskDramaLink).filter(SyncTaskDramaLink.task_uid == str(task.task_uid)).delete(synchronize_session=False)
        if _normalize_uids(sync_task_uids):
            raise bad_request("TASK_SYNC_LINK_NOT_ALLOWED", "仅追剧任务可关联同步任务")

    if sync_task_uids_present:
        if str(getattr(task, "task_type", "") or "") != "drama":
            if _normalize_uids(sync_task_uids):
                raise bad_request("TASK_SYNC_LINK_NOT_ALLOWED", "仅追剧任务可关联同步任务")
        else:
            _replace_sync_links_for_drama(db, task_uid=str(task.task_uid), sync_task_uids=sync_task_uids)
    db.flush()
    return task


def set_task_enabled(db: Session, task_id: int, enabled: bool) -> Task:
    task = get_task(db, task_id)
    task.enabled = enabled
    return task


def delete_task(db: Session, task_id: int) -> None:
    from sqlalchemy import update as sa_update
    from app.models.subreq import SubreqRequest
    from app.models.subscriptions import DoubanSubscriptionItem, MoviePilotSubscription

    task = get_task(db, task_id)
    tid = int(task.id)
    db.query(SyncTaskDramaLink).filter(SyncTaskDramaLink.task_uid == str(task.task_uid)).delete(synchronize_session=False)
    # v2.42.0: 清除外部求片/豆瓣/MoviePilot 订阅表中的悬空 linked_task_id
    db.execute(sa_update(SubreqRequest).where(SubreqRequest.linked_task_id == tid).values(linked_task_id=None))
    db.execute(sa_update(DoubanSubscriptionItem).where(DoubanSubscriptionItem.linked_task_id == tid).values(linked_task_id=None))
    db.execute(sa_update(MoviePilotSubscription).where(MoviePilotSubscription.linked_task_id == tid).values(linked_task_id=None))
    db.delete(task)
    db.flush()


def run_task(db: Session, task_id: int):
    task = get_task(db, task_id)
    executor = TaskExecutor(db)
    execution = executor.run_task(task)
    return execution
