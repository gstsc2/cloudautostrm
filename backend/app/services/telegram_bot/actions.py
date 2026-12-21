from __future__ import annotations

import json
import logging
import posixpath
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
import time

logger = logging.getLogger(__name__)
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.services.task_share_preview import preview_share_link as post_share_preview
from app.core.errors import ApiError, bad_request, not_found
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.adapters.aliyun_adapter import AliyunAdapter
from app.extensions.adapters.drive_auth import DriveAuthRequired
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.models.notification_setting import NotificationSetting
from app.models.sync_execution import SyncExecution
from app.models.sync_task import SyncTask
from app.models.sync_task_drama_link import SyncTaskDramaLink
from app.models.task import Task
from app.models.task_execution import TaskExecution
from app.services.drive_account_auth_sessions import create_auth_session, delete_auth_session, get_auth_session
from app.services.dashboard_drama import build_drama_overview
from app.services.lsdir_engine.profiles import get_drive_scan_profile
from app.services.drive_account_probe_scheduler import (
    get_or_create_drive_account_probe_scheduler_setting,
    update_drive_account_probe_scheduler_setting,
)
from app.services.drive_accounts import (
    build_capacity_overview,
    create_drive_account,
    get_drive_account,
    list_drive_accounts,
    probe_drive_account,
    merge_runtime_account_config,
    refresh_drive_account_profiles,
    serialize_drive_account,
    set_default_drive_account,
    set_default_drive_account,
    set_drive_account_enabled,
    sign_in_drive_account,
    supported_drive_types,
    update_drive_account,
)
from app.services.magic_regex import list_enabled_effective_rules_for_picker
from app.services.media_discovery import tmdb_detail, tmdb_search
from app.services.notifications.sender import send_test
from app.services.notifications import legacy_notify
from app.services.notifications.settings import (
    get_or_create_notification_setting,
    get_runtime_notification_config,
    update_notification_setting,
)
from app.services.offline_downloads import resolve_default_offline_savepath, resolve_offline_account
from app.services.openlist_client_factory import get_openlist_client
from app.services.resource_share_identity import normalize_share_identity, sanitize_share_url
from app.services.share_preview_batch import preview_share_batch
from app.services.share_preview_outcome import is_preview_usable_for_binding, preview_link_status
from app.services.openlist_settings import get_or_create_openlist_setting, load_openlist_config, update_openlist_setting
from app.services.resource_search import fetch_task_suggestions, list_sources, update_source
from app.schemas.task_browse import DriveBrowseIn, SharePreviewBatchIn, SharePreviewIn
from app.services.drive_browse import browse_drive_directory
from app.services.sync_tasks import (
    browse_local_dir,
    coerce_netdisk_path_to_base,
    create_sync_task,
    delete_sync_task,
    get_sync_task,
    get_netdisk_sync_base_path,
    list_sync_execution_files,
    list_sync_executions,
    list_sync_tasks,
    update_sync_task,
    validate_netdisk_sync_account,
)
from app.extensions.runtime.sync_executor import SyncExecutor
from app.services import audit
from app.services.task_scheduler import get_or_create_task_scheduler_setting, update_task_scheduler_setting
from app.services.task_share_links import (
    MAX_SHARE_LINKS,
    load_share_links,
)
from app.services.task_share_links import check_task_share_links as _svc_check_share_links
from app.services.task_share_links import promote_link as _svc_promote_link
from app.services.task_share_links import replace_active_link as _svc_replace_active_link
from app.services.task_share_links import set_share_links_from_urls as _svc_set_share_links
from app.services.tasks import (
    create_task,
    delete_task,
    get_task,
    list_tasks_recent_executions,
    set_task_enabled,
    update_task,
)
from app.extensions.runtime.task_executor import TaskExecutor
from app.services.tmdb_settings import get_or_create_tmdb_setting, get_tmdb_runtime_config, load_tmdb_config, update_tmdb_setting


# 备用链接上限：主链接 + 备用链接合计不超过 MAX_SHARE_LINKS
MAX_BACKUP_LINKS = MAX_SHARE_LINKS - 1


def _loads(value: str | None) -> dict[str, Any]:
    if not value:
        return {}
    try:
        payload = json.loads(value)
    except (TypeError, ValueError) as exc:
        logger.debug("telegram_bot.actions parse json skipped: %s", exc)
        return {}
    return payload if isinstance(payload, dict) else {}


def _dump_dt(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _loads_json_detail(value: str | None) -> dict[str, Any]:
    if not value:
        return {}
    try:
        payload = json.loads(value)
    except (TypeError, ValueError) as exc:
        logger.debug("telegram_bot.actions parse json skipped: %s", exc)
        return {}
    return payload if isinstance(payload, dict) else {}


def _pick_ingest_account(db: Session, drive_type: str | None = None) -> DriveAccount | None:
    from app.services.drive_account_roles import get_account_role, is_non_ingest_role

    stmt = select(DriveAccount).where(DriveAccount.enabled.is_(True))
    if drive_type:
        stmt = stmt.where(DriveAccount.drive_type == drive_type)
    stmt = stmt.order_by(DriveAccount.priority.asc(), DriveAccount.is_default.desc(), DriveAccount.id.asc())
    writable = [a for a in db.execute(stmt).scalars().all() if not is_non_ingest_role(get_account_role(a))]
    if not writable:
        return None
    active = next((a for a in writable if str(a.runtime_status or "").strip().lower() == "active"), None)
    return active if active is not None else writable[0]


def _pick_default_account_name(db: Session, drive_type: str) -> str | None:
    acc = _pick_ingest_account(db, drive_type=drive_type)
    return None if acc is None else str(acc.name)


def _pick_any_default_account(db: Session) -> DriveAccount | None:
    return _pick_ingest_account(db)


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


def _bool_is_dir(payload: dict[str, Any]) -> bool:
    if payload.get("is_dir") is not None:
        return bool(payload.get("is_dir"))
    if payload.get("isdir") is not None:
        return str(payload.get("isdir")) in ("1", "true", "True")
    if payload.get("dir") is not None:
        return bool(payload.get("dir"))
    if payload.get("kind") in ("folder", "dir", "directory"):
        return True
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


def _pick_name(payload: dict[str, Any]) -> str:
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


def _pick_fid(payload: dict[str, Any]) -> str:
    return str(payload.get("fid") or payload.get("fs_id") or payload.get("file_id") or payload.get("id") or payload.get("fileId") or "")


def _pick_updated_at(payload: dict[str, Any]) -> Any | None:
    return payload.get("updated_at") or payload.get("modified_at") or payload.get("mtime") or payload.get("update_time")


def _pick_size(payload: dict[str, Any]) -> int | None:
    value = payload.get("size")
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        logger.debug("telegram_bot.actions parse int skipped value=%r: %s", value, exc)
        return None


def _tmdb_display_title(item: dict[str, Any]) -> str:
    media_type = str(item.get("media_type") or "").strip().lower()
    if media_type == "movie":
        return str(item.get("title") or item.get("original_title") or "").strip()
    return str(item.get("name") or item.get("original_name") or "").strip()


def _tmdb_display_date(item: dict[str, Any]) -> str:
    media_type = str(item.get("media_type") or "").strip().lower()
    if media_type == "movie":
        return str(item.get("release_date") or "").strip()
    return str(item.get("first_air_date") or "").strip()


def _tmdb_year(item: dict[str, Any]) -> str:
    raw = _tmdb_display_date(item)
    return raw[:4] if len(raw) >= 4 else ""


def _tmdb_standard_keyword(item: dict[str, Any]) -> str:
    title = _tmdb_display_title(item)
    year = _tmdb_year(item)
    media_type = str(item.get("media_type") or "").strip().lower()
    if media_type == "movie" and title and year:
        return f"{title} {year}"
    return title


def _first_http_url(text: str) -> str | None:
    normalized = str(text or "").strip().replace("？", "?").replace("＆", "&")
    match = re.search(r"https?://[^\s]+", normalized)
    if not match:
        return None
    return str(match.group(0) or "").strip() or None


def _all_resource_urls(text: str) -> list[str]:
    normalized = str(text or "").strip().replace("？", "?").replace("＆", "&")
    urls = re.findall(r"(?:https?://|magnet:\?)[^\s]+", normalized, re.IGNORECASE)
    return list(dict.fromkeys([x for x in urls if x]))


def _extract_share_fid(shareurl: str) -> str | None:
    identity = normalize_share_identity(shareurl)
    return (identity[2] or None) if identity else None


def _rewrite_shareurl_with_fid(shareurl: str, fid: str | None) -> str:
    from app.services.telegram_bot.handlers_helpers import task_shareurl

    return task_shareurl(shareurl, fid)


def _is_video_filename(name: str) -> bool:
    return bool(re.search(r"\.(mp4|mkv|mov|m4v|avi|mpeg|ts|flv|wmv|webm|cas)$", str(name or "").strip(), flags=re.IGNORECASE))


def share_sort_timestamp(value: Any) -> float:
    try:
        number = float(value)
        return number if number > 1e12 else number * 1000
    except (TypeError, ValueError) as exc:
        logger.debug("telegram_bot.actions share_sort_timestamp numeric skipped: %s", exc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.timestamp() * 1000
    except (TypeError, ValueError, OSError) as exc:
        logger.debug("telegram_bot.actions share_sort_timestamp iso skipped: %s", exc)
        return 0.0


def _format_display_datetime(value: Any) -> str:
    if value in (None, ""):
        return "-"
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    raw = str(value).strip()
    if not raw:
        return "-"
    match = re.search(r"(-?\d{10,19})", raw)
    if match:
        try:
            number = float(match.group(1))
            while number > 1e12:
                number /= 1000.0
            if number > 0:
                return datetime.fromtimestamp(number).strftime("%Y-%m-%d %H:%M")
        except (TypeError, ValueError, OSError, OverflowError) as exc:
            logger.debug("telegram_bot.actions format numeric timestamp skipped: %s", exc)
    try:
        number = float(raw)
        while number > 1e12:
            number /= 1000.0
        if number > 0:
            return datetime.fromtimestamp(number).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError, OverflowError) as exc:
        logger.debug("telegram_bot.actions format float timestamp skipped: %s", exc)
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return raw


def _tv_progress_text(detail: dict[str, Any]) -> str:
    if not isinstance(detail, dict) or not detail:
        return ""
    seasons = int(detail.get("number_of_seasons") or 0) or 0
    total = int(detail.get("number_of_episodes") or 0) or 0
    last = detail.get("last_episode_to_air") if isinstance(detail.get("last_episode_to_air"), dict) else {}
    last_season = int((last or {}).get("season_number") or 0) or 0
    last_episode = int((last or {}).get("episode_number") or 0) or 0
    parts: list[str] = []
    if seasons > 0:
        parts.append(f"季数:{seasons}")
    if total > 0:
        parts.append(f"总集:{total}")
    if last_season > 0 and last_episode > 0:
        parts.append(f"当前:S{last_season:02d}E{last_episode:02d}")
    return " · ".join(parts)


def _task_execution_summary(execution: TaskExecution | None) -> dict[str, Any] | None:
    if execution is None:
        return None
    return {
        "id": int(execution.id),
        "status": str(execution.status or ""),
        "stage": str(getattr(execution, "stage", "") or "") or None,
        "message": str(execution.message or "") or None,
        "started_at": _dump_dt(execution.started_at),
        "finished_at": _dump_dt(execution.finished_at),
    }


def _sync_execution_summary(execution: SyncExecution | None) -> dict[str, Any] | None:
    if execution is None:
        return None
    stats = _loads(getattr(execution, "stats_json", None))
    return {
        "id": int(execution.id),
        "status": str(execution.status or ""),
        "stage": str(execution.stage or "") or None,
        "message": str(execution.message or "") or None,
        "started_at": _dump_dt(execution.started_at),
        "finished_at": _dump_dt(execution.finished_at),
        "cancel_requested_at": _dump_dt(getattr(execution, "cancel_requested_at", None)),
        "stats": stats,
        "recent_events": list(stats.get("recent_events") or []) if isinstance(stats, dict) else [],
    }


def _sync_endpoint_dict(db: Session, *, endpoint_type: str, path: str, account_id: int | None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "type": str(endpoint_type or ""),
        "path": str(path or ""),
        "account_id": int(account_id) if account_id else None,
    }
    if str(endpoint_type or "") != "netdisk" or not account_id:
        return payload
    account = db.get(DriveAccount, int(account_id))
    if account is None:
        return payload
    payload["account_name"] = str(getattr(account, "name", "") or "") or None
    payload["drive_type"] = str(getattr(account, "drive_type", "") or "") or None
    try:
        payload["base_path"] = get_netdisk_sync_base_path(account)
    except Exception:
        payload["base_path"] = None
    return payload


def _share_links_payload(task: Task) -> list[dict[str, Any]]:
    """任务的多分享链接明细：首位为活跃链接，顺序即转存优先级。"""
    active = str(getattr(task, "shareurl", "") or "").strip()
    return [{**link, "is_active": link["url"] == active} for link in load_share_links(task)]


def _task_to_dict(db: Session, task: Task) -> dict[str, Any]:
    sync_task_uids = (
        db.execute(
            select(SyncTaskDramaLink.sync_task_uid)
            .join(SyncTask, SyncTaskDramaLink.sync_task_uid == SyncTask.uid)
            .where(SyncTaskDramaLink.task_uid == str(task.task_uid))
            .order_by(SyncTaskDramaLink.sort_order.asc())
        )
        .scalars()
        .all()
    )
    sync_uid_list = [str(x) for x in sync_task_uids if x]
    sync_name_map: dict[str, str] = {}
    if sync_uid_list:
        rows = db.execute(select(SyncTask.uid, SyncTask.name).where(SyncTask.uid.in_(sync_uid_list))).all()
        sync_name_map = {str(uid): str(name or uid) for uid, name in rows if uid}
    latest_execution = None
    if getattr(task, "executions", None):
        latest_execution = sorted(task.executions, key=lambda x: x.id, reverse=True)[0]
    extra = _loads(task.extra_json)
    from app.services.drama_quality_policy import normalize_quality_state, prune_quality_state

    q_state = prune_quality_state(normalize_quality_state(extra.get("quality_state")))
    pending_wait_count = len(q_state.get("pending_episodes") or {})
    upgraded_count = len(q_state.get("upgraded_episodes") or {})
    hq_unavailable_hint = bool(q_state.get("high_quality_unavailable_hint"))
    return {
        "id": int(task.id),
        "task_uid": str(task.task_uid),
        "task_type": str(task.task_type or ""),
        "taskname": str(task.taskname or ""),
        "shareurl": str(task.shareurl or ""),
        "shareurls": _share_links_payload(task),
        "savepath": str(task.savepath or ""),
        "pattern": task.pattern,
        "replace": task.replace,
        "enddate": task.enddate,
        "ignore_extension": bool(task.ignore_extension),
        "sort_index": task.sort_index,
        "startfid": task.startfid,
        "account_name": task.account_name,
        "update_subdir": task.update_subdir,
        "shareurl_ban": task.shareurl_ban,
        "tmdb_id": task.tmdb_id,
        "tmdb_media_type": task.tmdb_media_type,
        "enabled": bool(task.enabled),
        "addition": _loads(task.addition_json),
        "extra": extra,
        "pending_wait_count": pending_wait_count,
        "upgraded_count": upgraded_count,
        "high_quality_unavailable_hint": hq_unavailable_hint,
        "sync_task_uids": sync_uid_list,
        "sync_task_names": [sync_name_map.get(uid, uid) for uid in sync_uid_list],
        "latest_execution": _task_execution_summary(latest_execution),
        "created_at": _dump_dt(task.created_at),
        "updated_at": _dump_dt(task.updated_at),
    }


def _sync_task_to_dict(db: Session, task: SyncTask) -> dict[str, Any]:
    links = (
        db.execute(
            select(SyncTaskDramaLink.task_uid)
            .join(Task, SyncTaskDramaLink.task_uid == Task.task_uid)
            .where(SyncTaskDramaLink.sync_task_uid == str(task.uid))
        )
        .scalars()
        .all()
    )
    drama_uid_list = [str(x) for x in links if x]
    drama_name_map: dict[str, str] = {}
    if drama_uid_list:
        rows = db.execute(select(Task.task_uid, Task.taskname).where(Task.task_uid.in_(drama_uid_list))).all()
        drama_name_map = {str(uid): str(name or uid) for uid, name in rows if uid}
    latest_execution = None
    if getattr(task, "executions", None):
        latest_execution = sorted(task.executions, key=lambda x: x.id, reverse=True)[0]
    return {
        "id": int(task.id),
        "uid": str(task.uid),
        "name": str(task.name or ""),
        "enabled": bool(task.enabled),
        "source": _sync_endpoint_dict(
            db,
            endpoint_type=str(task.source_type or ""),
            path=str(task.source_path or ""),
            account_id=getattr(task, "source_account_id", None),
        ),
        "target": _sync_endpoint_dict(
            db,
            endpoint_type=str(task.target_type or ""),
            path=str(task.target_path or ""),
            account_id=getattr(task, "target_account_id", None),
        ),
        "mode": str(task.mode or ""),
        "strategy": _loads(task.strategy_json),
        "addition": _loads(task.addition_json),
        "drama_task_uids": drama_uid_list,
        "drama_task_names": [drama_name_map.get(uid, uid) for uid in drama_uid_list],
        "latest_execution": _sync_execution_summary(latest_execution),
        "created_at": _dump_dt(task.created_at),
        "updated_at": _dump_dt(task.updated_at),
    }


@dataclass
class TelegramBotActions:
    db: Session
    initiator_user_id: str | None = None

    def build_status_summary(self) -> dict[str, Any]:
        drama = build_drama_overview(self.db, days=30)
        capacity = build_capacity_overview(self.db)
        sync_total = self.db.execute(select(func.count(SyncTask.id))).scalar_one()
        sync_running = (
            self.db.execute(select(func.count(SyncExecution.id)).where(SyncExecution.status == "running", SyncExecution.finished_at.is_(None)))
            .scalar_one()
        )
        task_total = self.db.execute(select(func.count(Task.id))).scalar_one()
        task_enabled = self.db.execute(select(func.count(Task.id)).where(Task.enabled.is_(True))).scalar_one()
        return {
            "tasks_total": int(task_total or 0),
            "tasks_enabled": int(task_enabled or 0),
            "sync_total": int(sync_total or 0),
            "sync_running": int(sync_running or 0),
            "drama_summary": drama.get("summary") or {},
            "capacity_summary": (capacity.get("summary") or {}),
            "updated_at": _dump_dt(datetime.now(timezone.utc).replace(tzinfo=None)),
        }

    def list_tasks(self, *, page: int = 1, page_size: int = 8, task_type: str | None = None) -> dict[str, Any]:
        page = max(1, int(page or 1))
        page_size = max(1, min(int(page_size), 200))
        count = select(func.count()).select_from(Task)
        total = self.db.scalar(count.where(Task.task_type == task_type) if task_type else count)
        items = list_tasks_recent_executions(self.db, limit=3, page=page, page_size=page_size, task_type=task_type)
        return {"items": [_task_to_dict(self.db, x) for x in items], "total": total, "page": page, "page_size": page_size}

    def get_task_detail(self, task_id: int) -> dict[str, Any]:
        rows = list_tasks_recent_executions(self.db, task_id=int(task_id), limit=1)
        if not rows:
            raise not_found("TASK_NOT_FOUND", "任务不存在")
        return _task_to_dict(self.db, rows[0])

    def toggle_task(self, task_id: int) -> dict[str, Any]:
        task = get_task(self.db, int(task_id))
        task = set_task_enabled(self.db, int(task.id), not bool(task.enabled))
        self.db.commit()
        self.db.refresh(task)
        return _task_to_dict(self.db, task)

    def delete_task(self, task_id: int) -> None:
        delete_task(self.db, int(task_id))
        self.db.commit()

    def save_task(self, *, task_id: int | None = None, payload: dict[str, Any]) -> dict[str, Any]:
        data = dict(payload or {})
        if task_id is None:
            task = create_task(self.db, **data)
        else:
            task = update_task(self.db, int(task_id), **data)
        self.db.commit()
        self.db.refresh(task)
        return _task_to_dict(self.db, task)

    def run_task(self, task_id: int) -> dict[str, Any]:
        task = get_task(self.db, int(task_id))
        self.db.close()
        execution = TaskExecutor(self.db).run_task(
            task,
            repair_banned_after=True, bypass_runweek=True,
            audit_actor=audit.SystemActor("Telegram 机器人"),
            audit_source=audit.SOURCE_MANUAL,
        )
        return _task_execution_summary(execution) or {}

    def flush_pending_quality_wait(self, task_id: int) -> dict[str, Any]:
        """v2.59.0: 复用 task_drama_ops.flush_pending_quality_wait 立刻转存挂起集数并返回真实结果。"""
        from sqlalchemy.orm import sessionmaker
        from app.services.task_drama_ops import flush_pending_quality_wait as _flush_pending_quality_wait

        bind = self.db.get_bind()
        self.db.commit()
        sf = sessionmaker(bind=bind, autoflush=False, autocommit=False)
        return _flush_pending_quality_wait(
            task_id=int(task_id),
            actor_user=audit.SystemActor("Telegram 机器人"),
            client_ip=None,
            user_agent="telegram-bot",
            session_factory=sf,
        )

    def list_task_executions(self, task_id: int, *, limit: int = 5) -> list[dict[str, Any]]:
        rows = (
            self.db.execute(select(TaskExecution).where(TaskExecution.task_id == int(task_id)).order_by(TaskExecution.id.desc()).limit(int(limit)))
            .scalars()
            .all()
        )
        return [_task_execution_summary(x) or {} for x in rows]

    def search_resources(
        self,
        keyword: str,
        *,
        drive_type: str | None = None,
        tmdb_id: int | None = None,
        media_type: str | None = None,
    ) -> dict[str, Any]:
        from sqlalchemy.orm import sessionmaker
        from app.core.net_safety import scrub_sensitive_text

        use_db = self.db if self.db.in_transaction() else None
        sf = None if use_db is not None else sessionmaker(bind=self.db.get_bind(), autoflush=False, autocommit=False)
        items, changed, message = fetch_task_suggestions(
            use_db,
            keyword=keyword,
            deep=0,
            drive_type=drive_type,
            tmdb_id=tmdb_id,
            media_type=media_type,
            session_factory=sf,
        )
        verified_items: list[dict[str, Any]] = [dict(x) for x in items]
        shareurls = [
            str(x.get("shareurl") or "").strip()
            for x in items
            if str(x.get("shareurl") or "").strip() and not str(x.get("shareurl") or "").strip().lower().startswith("magnet:?")
        ][:12]
        if shareurls:
            preview_map: dict[str, Any] = {}
            preview_failed = False
            try:
                batch_out, preview_changed = preview_share_batch(
                    self.db, SharePreviewBatchIn(shareurls=shareurls, account_name=None),
                    per_item_timeout_s=4.0, total_budget_s=6.0,
                )
                if preview_changed:
                    changed = True
                for row in batch_out.items or []:
                    key = str(row.shareurl or "").strip()
                    if key:
                        preview_map[key] = row
            except Exception:
                preview_failed = True
            checked_set = set(shareurls)
            ok_count = 0
            fail_count = 0
            for item in verified_items:
                shareurl = str(item.get("shareurl") or "").strip()
                if not shareurl or shareurl not in checked_set:
                    continue
                preview_item = preview_map.get(shareurl)
                status = item["status"] = preview_link_status(preview_item)
                item["verify"] = None if status == "unknown" else status == "ok"
                if preview_item is None:
                    continue
                item["pdir_fid"] = str(preview_item.pdir_fid or preview_item.resolved_pdir_fid or "") or None
                item["resolved_pdir_fid"] = str(preview_item.resolved_pdir_fid or preview_item.pdir_fid or "") or None
                item["latest_video"] = preview_item.latest_video.model_dump(mode="json") if hasattr(preview_item.latest_video, "model_dump") else preview_item.latest_video
                item["suggested_account_name"] = str(preview_item.suggested_account_name or "") or None
                ok_count += status == "ok"
                fail_count += status == "invalid"
            max_size = max([int((x.get("latest_video") or {}).get("size") or 0) for x in verified_items] or [0])
            for item in verified_items:
                size = int((item.get("latest_video") or {}).get("size") or 0)
                item["max_video"] = bool(max_size > 0 and size == max_size)
            verified_items.sort(
                key=lambda x: (
                    -(int((x.get("latest_video") or {}).get("size") or 0)),
                    str(x.get("taskname") or ""),
                )
            )
            if checked_set:
                extra = f"链接校验: 可用 {ok_count} / 不可用 {fail_count} / 未知 {len(checked_set) - ok_count - fail_count}"
                message = f"{message}; {extra}" if message else extra
            if preview_failed:
                extra = "部分链接校验失败，已跳过异常批次"
                message = f"{message}; {extra}" if message else extra
        if changed:
            self.db.commit()
        return {"items": verified_items, "message": scrub_sensitive_text(message) if message else None}

    def inspect_share_text(self, text: str) -> dict[str, Any] | None:
        raw_text = str(text or "").strip()
        if not raw_text:
            return None
        candidates = self.extract_share_candidates(raw_text)
        if not candidates:
            return None
        picked = candidates[0]
        return self.inspect_share_candidate(raw_text, str(picked.get("shareurl") or raw_text))

    def extract_share_candidates(self, text: str) -> list[dict[str, Any]]:
        raw_text = str(text or "").strip()
        if not raw_text:
            return []
        candidates: list[dict[str, Any]] = []
        for url in _all_resource_urls(raw_text):
            if url.lower().startswith("magnet:?"):
                candidates.append({"shareurl": url.rstrip(".,;!?）)】]"), "drive_type": "magnet"})
                continue
            drive_type = AdapterRegistry.detect_drive_type(url)
            if drive_type is None:
                continue
            candidates.append({"shareurl": url, "drive_type": drive_type})
        if candidates:
            return candidates
        drive_type = AdapterRegistry.detect_drive_type(raw_text)
        if drive_type is None:
            return []
        extracted_url = _first_http_url(raw_text) or raw_text
        return [{"shareurl": extracted_url, "drive_type": drive_type}]

    def inspect_share_candidate(self, text: str, shareurl: str, *, editing: bool = False) -> dict[str, Any] | None:
        raw_text = str(text or "").strip()
        picked_shareurl = str(shareurl or "").strip()
        if not raw_text or not picked_shareurl:
            return None
        from app.services.telegram_capture import (
            TG_PREVIEW_SECONDS, infer_title_from_text, preview_telegram_share, with_share_passcode,
        )

        if picked_shareurl.lower().startswith("magnet:?"):
            try:
                account = resolve_offline_account(self.db, None)
            except ApiError:
                account = None
            return {
                "raw_text": raw_text, "drive_type": "magnet", "parsed": True,
                "shareurl": picked_shareurl, "resolved_shareurl": picked_shareurl,
                "preview_ok": True, "preview_message": "",
                "suggested_taskname": infer_title_from_text(raw_text, picked_shareurl),
                "suggested_account_name": account.name if account else None,
                "suggested_savepath": resolve_default_offline_savepath(self.db, account) if account else "/离线下载",
            }
        drive_type = AdapterRegistry.detect_drive_type(picked_shareurl) or AdapterRegistry.detect_drive_type(raw_text)
        if drive_type is None:
            return None
        extracted_url = sanitize_share_url(picked_shareurl)
        adapter = AdapterFactory.create_adapter(str(drive_type), no_login=True, account_name="tg_share_text")
        pwd_id: str | None = None
        passcode = ""
        extracted_pdir_fid: Any = None
        if adapter is not None:
            try:
                # Scope adjacent passcodes to the selected link in multi-link posts.
                context = raw_text
                if len(_all_resource_urls(raw_text)) > 1 or picked_shareurl not in raw_text:
                    context = picked_shareurl + raw_text.partition(picked_shareurl)[2]
                pwd_id, passcode, extracted_pdir_fid, _ = adapter.extract_url(context)
            except Exception:
                pwd_id = None
                passcode = ""
                extracted_pdir_fid = None
        if not pwd_id:
            return {
                "raw_text": raw_text,
                "shareurl": extracted_url,
                "drive_type": drive_type,
                "parsed": False,
                "preview_ok": False,
                "preview_message": "无法解析分享链接",
                "matched_task": None,
                "suggested_account_name": None,
                "resolved_pdir_fid": None,
                "latest_video": None,
            }

        shareurl_value = with_share_passcode(extracted_url, drive_type, passcode)
        candidates = [raw_text, extracted_url, shareurl_value]
        task = self.db.scalar(select(Task).where(Task.shareurl.in_(candidates)).order_by(Task.id.asc()).limit(1))
        matched = _task_to_dict(self.db, task) if task is not None else None
        deadline = time.monotonic() + TG_PREVIEW_SECONDS
        try:
            preview_item = preview_telegram_share(
                self.db, shareurl_value, None, identify=not editing and task is None,
                deadline=deadline, preview=preview_share_batch,
            )
        except Exception:
            logger.warning("读取分享链接失败", exc_info=True)
            preview_item = None
        usable = is_preview_usable_for_binding(preview_item)
        identity = preview_item if usable and not editing and task is None else None
        fid = getattr(preview_item, "resolved_pdir_fid", None)
        if usable and fid is None:
            fid = getattr(preview_item, "pdir_fid", None)
        # 旧版只返回已解析的链接范围。显式半扫、失败或空目录都不能改写范围。
        if not usable and any(hasattr(preview_item, key) for key in ("preview_complete", "preview_state", "video_count", "ok")):
            fid = None
        resolved = _rewrite_shareurl_with_fid(shareurl_value, str(fid)) if fid is not None else shareurl_value
        latest_video: dict[str, Any] | None = None
        if preview_item is not None:
            latest_raw = getattr(preview_item, "latest_video", None)
            if latest_raw is not None:
                latest_video = latest_raw.model_dump(mode="json")
        return {
            "raw_text": raw_text,
            "shareurl": shareurl_value,
            "resolved_shareurl": resolved, "preview_deadline": deadline,
            "drive_type": drive_type,
            "parsed": True,
            "pwd_id": pwd_id,
            "passcode": passcode,
            "preview_ok": usable, "preview_status": preview_link_status(preview_item),
            "preview_complete": getattr(preview_item, "preview_complete", False),
            "preview_state": getattr(preview_item, "preview_state", None),
            "video_count": getattr(preview_item, "video_count", 0),
            "preview_message": getattr(preview_item, "message", None) if preview_item else "暂时无法预览，请稍后重试",
            "suggested_account_name": getattr(preview_item, "suggested_account_name", None),
            "share_title": getattr(preview_item, "share_title", None),
            "identified_title": getattr(identity, "identified_title", None),
            "identified_tmdb_id": getattr(identity, "identified_tmdb_id", None),
            "identified_media_type": getattr(identity, "identified_media_type", None),
            "identified_year": getattr(identity, "identified_year", None),
            "identified_aliases": getattr(identity, "identified_aliases", None),
            "identified_stage": getattr(identity, "identified_stage", None),
            "root_dir_names": list(getattr(preview_item, "root_dir_names", None) or []),
            "resolved_pdir_fid": str(fid) if fid is not None else None,
            "latest_video": latest_video,
            "matched_task": matched,
        }

    def preview_task_share(
        self,
        *,
        shareurl: str,
        account_name: str | None = None,
        pdir_fid: str | None = None,
        max_items: int = 200,
        taskname: str | None = None,
        pattern: str | None = None,
        replace: str | None = None,
        sort_index: int | None = None,
        savepath: str | None = None,
        ignore_extension: bool | None = None,
        update_subdir: str | None = None,
        startfid: str | None = None,
        tmdb_id: int | None = None,
        tmdb_media_type: str | None = None,
    ) -> dict[str, Any]:
        payload = SharePreviewIn(
            shareurl=str(shareurl or "").strip(),
            account_name=str(account_name or "").strip() or None,
            pdir_fid=str(pdir_fid or "").strip() or None,
            max_items=int(max_items or 200),
            taskname=str(taskname or "").strip() or None,
            pattern=str(pattern or "").strip() or None,
            replace=str(replace or "").strip() or None,
            sort_index=sort_index,
            savepath=str(savepath or "").strip() or None,
            ignore_extension=ignore_extension,
            update_subdir=str(update_subdir or "").strip() or None,
            startfid=str(startfid or "").strip() or None,
            tmdb_id=tmdb_id,
            tmdb_media_type=str(tmdb_media_type or "").strip() or None,
        )
        out = post_share_preview(payload, db=self.db)
        data = out.model_dump(mode="json")
        resolved_fid = str(data.get("pdir_fid") or "").strip()
        data["shareurl"] = payload.shareurl
        data["resolved_shareurl"] = _rewrite_shareurl_with_fid(payload.shareurl, resolved_fid or payload.pdir_fid)
        items = list(data.get("items") or [])
        for item in items:
            if not isinstance(item, dict):
                continue
            item["updated_at_display"] = _format_display_datetime(item.get("updated_at"))
        items.sort(key=lambda x: (not bool(x.get("is_dir")), -share_sort_timestamp(x.get("updated_at")), str(x.get("name") or "").lower()))
        data["items"] = items
        return data

    def search_tmdb_media(self, keyword: str, *, media_type: str = "multi", year: str | None = None) -> dict[str, Any]:
        configured, items, page_no, total_pages, total_results = tmdb_search(
            self.db, q=keyword, search_type=media_type, page=1, year=year
        )
        rows: list[dict[str, Any]] = []
        for item in items:
            row = dict(item)
            mt = str(row.get("media_type") or "").strip().lower()
            tid = int(row.get("id") or 0) or 0
            detail_data: dict[str, Any] = {}
            update_weekdays: list[int] = []
            episode_weekdays: list[int] = []
            if configured and mt in {"movie", "tv"} and tid > 0:
                try:
                    _ok, detail_data, update_weekdays, episode_weekdays = tmdb_detail(self.db, media_type=mt, tmdb_id=tid)  # type: ignore[arg-type]
                except Exception:
                    detail_data = {}
                    update_weekdays = []
                    episode_weekdays = []
            row["display_title"] = _tmdb_display_title(row)
            row["display_date"] = _tmdb_display_date(row)
            row["standard_keyword"] = _tmdb_standard_keyword(row)
            row["detail"] = detail_data
            row["progress_text"] = _tv_progress_text(detail_data) if mt == "tv" else ""
            row["update_weekdays"] = update_weekdays
            row["episode_weekdays"] = episode_weekdays
            rows.append(row)
        self.db.commit()
        return {
            "configured": configured,
            "items": rows,
            "page": page_no,
            "total_pages": total_pages,
            "total_results": total_results,
        }

    def replace_task_shareurl(self, task_id: int, shareurl: str, *, account_name: str | None = None, tmdb_id: int | None = None, tmdb_media_type: str | None = None) -> dict[str, Any]:
        """换主链接：新链接接管主位，旧主链接降为备用（同盘时），并清空封禁与 startfid。"""
        from app.services.task_drama_ops import verify_manual_drama_share_switch

        new_url = str(shareurl or "").strip()
        if not new_url:
            raise ValueError("分享链接不能为空")
        payload: dict[str, Any] = {}
        if account_name is not None:
            payload["account_name"] = account_name
        if tmdb_id:
            payload["tmdb_id"] = int(tmdb_id)
        if tmdb_media_type:
            payload["tmdb_media_type"] = str(tmdb_media_type)
        task = get_task(self.db, int(task_id))
        if str(getattr(task, "task_type", "") or "") == "drama":
            verify_manual_drama_share_switch(self.db, task, new_url)
            _svc_replace_active_link(self.db, task, new_url, source="manual")
        else:
            payload["shareurl"] = new_url
        if payload:
            task = update_task(self.db, int(task_id), **payload)
        self.db.commit()
        self.db.refresh(task)
        return _task_to_dict(self.db, task)

    def append_task_share_links(self, task_id: int, shareurls: list[str]) -> dict[str, Any]:
        """把链接追加为备用链接：去重 / 同盘 / 上限不合规的项直接跳过并回报统计。"""
        task = get_task(self.db, int(task_id))
        if str(getattr(task, "task_type", "") or "") != "drama":
            raise ValueError("仅追剧任务支持多个分享链接")
        existing = [x["url"] for x in load_share_links(task)]
        active = str(getattr(task, "shareurl", "") or "").strip()
        active_drive_type = AdapterRegistry.detect_drive_type(active) if active else None
        used = set(existing)
        added: list[str] = []
        skipped_duplicate = 0
        skipped_drive_type = 0
        skipped_limit = 0
        for raw in shareurls or []:
            url = str(raw or "").strip()
            if not url:
                continue
            if url in used:
                skipped_duplicate += 1
                continue
            if active_drive_type is not None and AdapterRegistry.detect_drive_type(url) != active_drive_type:
                skipped_drive_type += 1
                continue
            if len(existing) + len(added) >= MAX_SHARE_LINKS:
                skipped_limit += 1
                continue
            used.add(url)
            added.append(url)
        if added:
            _svc_set_share_links(self.db, task, existing + added)
            self.db.commit()
            self.db.refresh(task)
        return {
            "added": len(added),
            "skipped_duplicate": skipped_duplicate,
            "skipped_drive_type": skipped_drive_type,
            "skipped_limit": skipped_limit,
            "task": _task_to_dict(self.db, task),
        }

    def check_task_share_links(self, task_id: int, *, shareurls: list[str] | None = None) -> list[dict[str, Any]]:
        """校验已保存任务的链接：结果写回链接列表，传入的草稿新链接仅返回结果。"""
        task = get_task(self.db, int(task_id))
        results = _svc_check_share_links(self.db, task, shareurls=shareurls)
        self.db.commit()
        return results

    def preview_share_links(self, shareurls: list[str], *, account_name: str | None = None) -> list[dict[str, Any]]:
        """校验尚未保存的链接列表：仅预检不落库，供新建任务草稿使用。"""
        urls = [str(x or "").strip() for x in (shareurls or [])]
        urls = list(dict.fromkeys(x for x in urls if x))
        if not urls:
            return []
        out, changed = preview_share_batch(
            self.db, SharePreviewBatchIn(shareurls=urls, account_name=account_name or None),
            per_item_timeout_s=4.0, total_budget_s=6.0,
        )
        if changed:
            self.db.commit()
        by_url = {str(getattr(x, "shareurl", "") or "").strip(): x for x in (out.items or [])}
        results: list[dict[str, Any]] = []
        for url in urls:
            row = by_url.get(url)
            ok = is_preview_usable_for_binding(row)
            message = (str(getattr(row, "message", "") or "").strip() or None) if row is not None else "验证无结果"
            results.append({"url": url, "ok": ok, "message": None if ok else message, "status": preview_link_status(row)})
        return results

    def promote_task_share_link(self, task_id: int, shareurl: str) -> dict[str, Any]:
        """把已保存任务的某条链接切为主链接（强制过身份与版本锁保护，清空封禁与 startfid）。"""
        from app.services.drama_share_expiry import redact_share_url_for_log
        from app.services.task_drama_ops import verify_manual_drama_share_switch

        task = get_task(self.db, int(task_id))
        url = str(shareurl or "").strip()
        if url not in {x["url"] for x in load_share_links(task)}:
            raise ValueError("该链接不在任务的链接列表中")
        verify_manual_drama_share_switch(self.db, task, url)
        if not _svc_promote_link(self.db, int(task.id), url, source="manual"):
            raise ValueError("该链接不在任务的链接列表中")
        audit.audit_log(
            self.db, actor=audit.SystemActor("Telegram 机器人"), action="task.shareurl_switch",
            summary=audit.action_label("task.shareurl_switch"), target_type="task", target_id=task.id,
            target_name=str(task.taskname or ""), source=audit.SOURCE_MANUAL,
            detail=f"Telegram 机器人切换主链接：{redact_share_url_for_log(url)}",
        )
        self.db.commit()
        self.db.refresh(task)
        return _task_to_dict(self.db, task)

    def detect_drive_type(self, shareurl: str) -> str | None:
        return AdapterRegistry.detect_drive_type(str(shareurl or "").strip())

    def list_sync_tasks(self, *, page: int = 1, page_size: int = 8) -> dict[str, Any]:
        page = max(1, int(page or 1))
        items = list_sync_tasks(self.db)
        total = len(items)
        start = (page - 1) * page_size
        sliced = items[start : start + page_size]
        return {"items": [_sync_task_to_dict(self.db, x) for x in sliced], "total": total, "page": page, "page_size": page_size}

    def list_sync_task_options(self) -> list[dict[str, Any]]:
        items = list_sync_tasks(self.db)
        return [
            {
                "id": int(item.id),
                "uid": str(item.uid or ""),
                "name": str(item.name or ""),
                "enabled": bool(item.enabled),
                "mode": str(item.mode or ""),
            }
            for item in items
        ]

    def list_sync_netdisk_accounts(self) -> list[dict[str, Any]]:
        rows = (
            self.db.execute(select(DriveAccount).where(DriveAccount.enabled.is_(True)).order_by(DriveAccount.is_default.desc(), DriveAccount.id.asc()))
            .scalars()
            .all()
        )
        items: list[dict[str, Any]] = []
        for account in rows:
            try:
                valid = validate_netdisk_sync_account(self.db, int(account.id))
                base_path = get_netdisk_sync_base_path(valid)
            except Exception as exc:
                logger.debug("telegram_bot.actions skip invalid sync account id=%s: %s", getattr(account, "id", None), exc)
                continue
            items.append(
                {
                    "id": int(valid.id),
                    "name": str(valid.name or ""),
                    "drive_type": str(valid.drive_type or ""),
                    "base_path": base_path,
                }
            )
        return items

    def list_drama_task_options(self) -> list[dict[str, Any]]:
        stmt = select(Task.id, Task.task_uid, Task.taskname, Task.enabled).where(Task.task_type == "drama")
        return [dict(row) for row in self.db.execute(stmt.order_by(Task.id.desc())).mappings()]

    def get_sync_task_detail(self, sync_task_id: int) -> dict[str, Any]:
        item = _sync_task_to_dict(self.db, get_sync_task(self.db, int(sync_task_id)))
        latest_execution = item.get("latest_execution") or {}
        execution_id = latest_execution.get("id")
        if execution_id:
            item["recent_files"] = self.list_sync_execution_files_summary(int(sync_task_id), int(execution_id), limit=5)
        else:
            item["recent_files"] = []
        return item

    def toggle_sync_task(self, sync_task_id: int) -> dict[str, Any]:
        task = get_sync_task(self.db, int(sync_task_id))
        task = update_sync_task(self.db, int(task.id), enabled=(not bool(task.enabled)))
        self.db.commit()
        self.db.refresh(task)
        return _sync_task_to_dict(self.db, task)

    def delete_sync_task(self, sync_task_id: int) -> None:
        delete_sync_task(self.db, int(sync_task_id))
        self.db.commit()

    def save_sync_task(self, *, sync_task_id: int | None = None, payload: dict[str, Any]) -> dict[str, Any]:
        data = dict(payload or {})
        if sync_task_id is None:
            task = create_sync_task(self.db, **data)
        else:
            task = update_sync_task(self.db, int(sync_task_id), **data)
        self.db.commit()
        self.db.refresh(task)
        return _sync_task_to_dict(self.db, task)

    def run_sync_task(self, sync_task_id: int) -> dict[str, Any]:
        task = get_sync_task(self.db, int(sync_task_id))
        self.db.close()
        execution = SyncExecutor(self.db).run_sync_task(
            task,
            audit_actor=audit.SystemActor("Telegram 机器人"),
            audit_source=audit.SOURCE_MANUAL,
        )
        return _sync_execution_summary(execution) or {}

    def cancel_sync_task(self, sync_task_id: int) -> dict[str, Any] | None:
        execution = (
            self.db.execute(
                select(SyncExecution)
                .where(SyncExecution.sync_task_id == int(sync_task_id), SyncExecution.status == "running", SyncExecution.finished_at.is_(None))
                .order_by(SyncExecution.id.desc())
            )
            .scalars()
            .first()
        )
        if execution is None:
            return None
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        execution.cancel_requested_at = now
        execution.stage = "aborting"
        execution.message = "cancel requested from tg"
        execution.heartbeat_at = now
        self.db.commit()
        self.db.refresh(execution)
        return _sync_execution_summary(execution)

    def list_sync_executions(self, sync_task_id: int, *, limit: int = 5) -> list[dict[str, Any]]:
        rows = list_sync_executions(self.db, int(sync_task_id), limit=int(limit))
        return [_sync_execution_summary(x) or {} for x in rows]

    def list_sync_execution_files_summary(self, sync_task_id: int, sync_execution_id: int, *, limit: int = 10) -> list[dict[str, Any]]:
        rows = list_sync_execution_files(self.db, int(sync_task_id), int(sync_execution_id), offset=0, limit=int(limit))
        return [{"path": str(x.path or ""), "action": str(x.action or ""), "status": str(x.status or ""), "message": str(x.message or "") or None} for x in rows]

    def list_accounts(self, *, page: int = 1, page_size: int = 8) -> dict[str, Any]:
        page = max(1, int(page or 1))
        items = [serialize_drive_account(x) for x in list_drive_accounts(self.db)]
        total = len(items)
        start = (page - 1) * page_size
        sliced = items[start : start + page_size]
        return {"items": sliced, "total": total, "page": page, "page_size": page_size}

    def get_account_detail(self, account_id: int) -> dict[str, Any]:
        return serialize_drive_account(get_drive_account(self.db, int(account_id)))

    def set_account_default(self, account_id: int) -> dict[str, Any]:
        account = set_default_drive_account(self.db, int(account_id))
        self.db.commit()
        self.db.refresh(account)
        return serialize_drive_account(account)

    def toggle_account(self, account_id: int) -> dict[str, Any]:
        account = get_drive_account(self.db, int(account_id))
        if bool(account.enabled):
            account = set_drive_account_enabled(self.db, int(account_id), False)
        else:
            self.db.rollback()
            account = probe_drive_account(self.db, int(account_id), initiator_user_id=self.initiator_user_id)
            if getattr(account, "runtime_status", None) == "active":
                set_drive_account_enabled(self.db, int(account_id), True)
        self.db.commit()
        self.db.refresh(account)
        return serialize_drive_account(account)

    def probe_account(self, account_id: int) -> dict[str, Any]:
        account = probe_drive_account(self.db, int(account_id), initiator_user_id=self.initiator_user_id)
        self.db.commit()
        self.db.refresh(account)
        return serialize_drive_account(account)

    def sign_in_account(self, account_id: int) -> dict[str, Any]:
        result = sign_in_drive_account(self.db, int(account_id))
        self.db.commit()
        return result

    def refresh_accounts(self) -> list[dict[str, Any]]:
        items = refresh_drive_account_profiles(self.db, owner_user_id=self.initiator_user_id)
        self.db.commit()
        for item in items:
            self.db.refresh(item)
        return [serialize_drive_account(x) for x in items]

    def save_account(self, *, account_id: int | None = None, payload: dict[str, Any]) -> dict[str, Any]:
        data = dict(payload or {})
        if account_id is None:
            account = create_drive_account(self.db, **data)
        else:
            account = update_drive_account(self.db, int(account_id), **data)
        self.db.commit()
        self.db.refresh(account)
        return serialize_drive_account(account)

    def get_drive_types(self) -> list[dict[str, Any]]:
        return supported_drive_types()

    def list_account_names(self) -> list[str]:
        from app.services.drive_account_roles import get_account_role, is_non_ingest_role

        rows = (
            self.db.execute(
                select(DriveAccount)
                .where(DriveAccount.enabled.is_(True))
                .order_by(DriveAccount.priority.asc(), DriveAccount.is_default.desc(), DriveAccount.id.asc())
            )
            .scalars()
            .all()
        )
        return [str(x.name) for x in rows if x.name and not is_non_ingest_role(get_account_role(x))]

    def list_magic_regex_rules(self) -> list[dict[str, str]]:
        return [dict(item) for item in list_enabled_effective_rules_for_picker(self.db)]

    def browse_task_drive(
        self,
        *,
        dir_path: str,
        account_name: str | None = None,
        shareurl: str | None = None,
        max_items: int = 100,
    ) -> dict[str, Any]:
        from app.services.drive_browse import directory_items, resolve_directory_account, resolve_directory_adapter

        account = resolve_directory_account(self.db, account_name, shareurl)
        chosen_account, drive_type = account.name, account.drive_type
        adapter = resolve_directory_adapter(self.db, account)

        raw_dir_path = str(dir_path or "").strip() or "/"
        is_fid_mode = ("/" not in raw_dir_path) and (raw_dir_path not in ("/", "0"))
        normalized_path = re.sub(r"/+", "/", raw_dir_path)
        if not normalized_path.startswith("/") and not is_fid_mode:
            normalized_path = "/" + normalized_path
        normalized_path = normalized_path.rstrip("/") or "/"

        paths: list[dict[str, str]] = []
        if raw_dir_path in ("/", "0"):
            pdir_fid = str(get_drive_scan_profile(drive_type).root_fid or "0")
        elif is_fid_mode:
            pdir_fid = raw_dir_path
        else:
            fid_list = adapter.get_fids([normalized_path]) or []
            match = None
            for item in fid_list:
                item_path = item.get("file_path") or item.get("path") or item.get("filePath")
                if item_path == normalized_path:
                    match = item
                    break
            if match is None and fid_list:
                match = fid_list[0]
            pdir_fid = str(match.get("fid")) if match and match.get("fid") else None

            segments = [s for s in normalized_path.split("/") if s]
            if segments:
                accum_paths = ["/" + "/".join(segments[: i + 1]) for i in range(len(segments))]
                fid_arr = adapter.get_fids(accum_paths) or []
                fid_map: dict[str, str] = {}
                for item in fid_arr:
                    p = item.get("file_path") or item.get("path") or item.get("filePath")
                    f = item.get("fid")
                    if p and f:
                        fid_map[str(p)] = str(f)
                for i, name in enumerate(segments):
                    fid_val = fid_map.get(accum_paths[i])
                    if fid_val:
                        paths.append({"fid": fid_val, "name": name})

        if not pdir_fid:
            return {
                "account_name": chosen_account,
                "drive_type": drive_type,
                "dir_path": raw_dir_path,
                "exists": False,
                "pdir_fid": None,
                "items": [],
                "paths": paths,
            }

        listing = adapter.ls_dir(str(pdir_fid), max_items=int(max_items))
        raw_items = directory_items(listing)
        items: list[dict[str, Any]] = []
        for raw in raw_items[: int(max_items)]:
            fid = _pick_fid(raw)
            name = _pick_name(raw)
            if not fid or not name:
                continue
            items.append(
                {
                    "fid": fid,
                    "name": name,
                    "is_dir": _bool_is_dir(raw),
                    "updated_at": _pick_updated_at(raw),
                    "size": _pick_size(raw),
                    "include_items": raw.get("children_count") or raw.get("include_items"),
                }
            )
        items.sort(key=lambda x: (not bool(x.get("is_dir")), str(x.get("name") or "").lower()))
        return {
            "account_name": chosen_account,
            "drive_type": drive_type,
            "dir_path": raw_dir_path,
            "exists": True,
            "pdir_fid": str(pdir_fid),
            "items": items,
            "paths": paths,
        }

    def browse_sync_path(self, *, path_type: str, dir_path: str, max_items: int = 100, account_id: int | None = None) -> dict[str, Any]:
        path_type = str(path_type or "").strip().lower()
        if path_type == "local":
            rel, exists, items, paths = browse_local_dir(dir_path)
            items.sort(key=lambda x: (not bool(x.get("is_dir")), str(x.get("name") or "").lower()))
            return {"path_type": path_type, "dir_path": rel, "exists": exists, "items": items[: int(max_items)], "paths": paths}
        if path_type == "openlist":
            client = get_openlist_client(self.db)
            normalized = "/" + posixpath.normpath(str(dir_path or "").strip() or "/").lstrip("/")
            if normalized != "/" and normalized.endswith("/"):
                normalized = normalized.rstrip("/")
            segments = [s for s in normalized.split("/") if s]
            paths = [{"name": name, "path": "/" + "/".join(segments[: i + 1])} for i, name in enumerate(segments)]
            try:
                resp = client.fs_list(normalized, refresh=False, page=1, per_page=int(max_items))
            except Exception:
                return {"path_type": path_type, "dir_path": normalized, "exists": False, "items": [], "paths": paths}
            data = resp.get("data") if isinstance(resp, dict) else None
            raw_items = None
            if isinstance(data, dict):
                raw_items = data.get("content") or data.get("items") or data.get("list") or data.get("files")
            if raw_items is None and isinstance(resp, dict):
                raw_items = resp.get("content") or resp.get("items") or resp.get("list") or resp.get("files")
            if not isinstance(raw_items, list):
                raw_items = []
            items: list[dict[str, Any]] = []
            for it in raw_items[: int(max_items)]:
                if not isinstance(it, dict):
                    continue
                name = str(it.get("name") or it.get("file_name") or it.get("fileName") or it.get("title") or "").strip()
                if not name or name in {".", ".."}:
                    continue
                full = posixpath.join(normalized.rstrip("/") or "/", name)
                if not full.startswith("/"):
                    full = "/" + full
                items.append(
                    {
                        "name": name,
                        "path": full,
                        "is_dir": bool(it.get("is_dir")) if it.get("is_dir") is not None else _bool_is_dir(it),
                        "updated_at": it.get("updated_at") or it.get("modified_at") or it.get("mtime"),
                        "size": _pick_size(it),
                    }
                )
            items.sort(key=lambda x: (not bool(x.get("is_dir")), str(x.get("name") or "").lower()))
            return {"path_type": path_type, "dir_path": normalized, "exists": True, "items": items, "paths": paths}
        if path_type == "netdisk":
            if account_id in (None, 0):
                raise bad_request("SYNC_NETDISK_ACCOUNT_INVALID", "请先选择网盘账号")
            account = validate_netdisk_sync_account(self.db, int(account_id))
            base_path = get_netdisk_sync_base_path(account)
            scoped_path = coerce_netdisk_path_to_base(dir_path, base_path)
            result = browse_drive_directory(
                self.db,
                DriveBrowseIn(dir_path=scoped_path, account_name=str(account.name or ""), max_items=int(max_items)),
            )
            current_path = str(result.dir_path or scoped_path)
            items = [
                {
                    "fid": str(item.fid or ""),
                    "name": str(item.name or ""),
                    "path": coerce_netdisk_path_to_base(posixpath.join(current_path.rstrip("/") or "/", str(item.name or "")), base_path),
                    "is_dir": bool(item.is_dir),
                    "updated_at": item.updated_at,
                    "size": item.size,
                    "include_items": item.include_items,
                }
                for item in list(result.items or [])
            ]
            items.sort(key=lambda x: (not bool(x.get("is_dir")), str(x.get("name") or "").lower()))
            return {
                "path_type": path_type,
                "dir_path": current_path,
                "base_path": str(result.base_path or base_path),
                "exists": bool(result.exists),
                "account_id": int(account.id),
                "account_name": str(account.name or ""),
                "drive_type": str(account.drive_type or ""),
                "items": items,
                "paths": [{"fid": str(p.fid or ""), "name": str(p.name or "")} for p in list(result.paths or [])],
            }
        raise ValueError("不支持的路径类型")

    def start_account_auth(self, account_id: int) -> dict[str, Any]:
        account = get_drive_account(self.db, int(account_id))
        if str(account.drive_type or "") == "aliyun":
            acc_cfg = AdapterRegistry.parse_config_json(account.drive_type, account.config_json, account.cookie)
            proxy_url = str((acc_cfg or {}).get("proxy_url") or "").strip()
            resp = AliyunAdapter.generate_qrcode(proxy_url=proxy_url or None)
            if not isinstance(resp, dict) or not resp.get("success"):
                raise bad_request("DRIVE_ACCOUNT_AUTH_FAILED", "生成二维码失败", detail=str((resp or {}).get("message") or ""))
            data = resp.get("data") or {}
            session = create_auth_session(
                initiator_user_id=self.initiator_user_id,
                account_id=account.id, drive_type=account.drive_type, method="qrcode",
                adapter={"t": data.get("t") or "", "ck": data.get("ck") or "", "proxy_url": proxy_url},
                payload={"qrcode_url": data.get("qrCodeUrl") or "", "status": "NEW"},
            )
            return {
                "account_id": int(account.id),
                "drive_type": str(account.drive_type or ""),
                "method": "qrcode",
                "session_id": session.session_id,
                "payload": dict(session.payload or {}),
            }
        try:
            probe_drive_account(self.db, int(account_id), initiator_user_id=self.initiator_user_id)
            self.db.commit()
        except ApiError as exc:
            if exc.code == "DRIVE_ACCOUNT_AUTH_REQUIRED":
                detail = _loads_json_detail(exc.detail)
                detail["message"] = exc.message
                return detail
            raise
        self.db.refresh(account)
        return {"account_id": int(account.id), "drive_type": str(account.drive_type or ""), "method": "done", "account": serialize_drive_account(account)}

    def get_account_auth_status(self, session_id: str) -> dict[str, Any]:
        session = get_auth_session(session_id, initiator_user_id=self.initiator_user_id)
        if session is None:
            raise not_found("DRIVE_ACCOUNT_AUTH_SESSION_NOT_FOUND", "认证会话已失效")
        return {
            "account_id": int(session.account_id),
            "drive_type": str(session.drive_type or ""),
            "method": str(session.method or ""),
            "session_id": str(session.session_id),
            "payload": dict(session.payload or {}),
        }

    def poll_account_auth_qrcode(self, session_id: str) -> dict[str, Any]:
        session = get_auth_session(session_id, initiator_user_id=self.initiator_user_id)
        if session is None:
            raise not_found("DRIVE_ACCOUNT_AUTH_SESSION_NOT_FOUND", "认证会话已失效")
        if session.method != "qrcode":
            raise bad_request("DRIVE_ACCOUNT_AUTH_METHOD_MISMATCH", "认证方式不匹配")
        meta = session.adapter or {}
        resp = AliyunAdapter.query_qrcode_status(str(meta.get("t") or ""), str(meta.get("ck") or ""), proxy_url=str(meta.get("proxy_url") or "").strip() or None)
        if not isinstance(resp, dict) or not resp.get("success"):
            raise bad_request("DRIVE_ACCOUNT_AUTH_FAILED", "查询二维码状态失败", detail=str((resp or {}).get("message") or ""))
        data = resp.get("data") or {}
        if str(data.get("status") or "") == "CONFIRMED" and str(data.get("refresh_token") or ""):
            delete_auth_session(session_id, initiator_user_id=self.initiator_user_id)
            account = self.db.get(DriveAccount, int(session.account_id))
            if account is None:
                raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "网盘账号不存在")
            config = AdapterRegistry.parse_config_json(account.drive_type, account.config_json, account.cookie)
            config["refresh_token"] = str(data.get("refresh_token") or "")
            update_drive_account(self.db, account.id, config=config)
            self.db.commit()
            account = probe_drive_account(self.db, account.id, initiator_user_id=self.initiator_user_id)
            self.db.commit()
            self.db.refresh(account)
            return {"done": True, "account": serialize_drive_account(account)}
        session.payload.update({"status": str(data.get("status") or ""), "message": str(data.get("message") or "")})
        self.db.commit()
        return {
            "done": False,
            "account_id": int(session.account_id),
            "drive_type": str(session.drive_type or ""),
            "method": "qrcode",
            "session_id": str(session.session_id),
            "payload": dict(session.payload or {}),
        }

    def send_account_auth_sms(self, session_id: str) -> dict[str, Any]:
        session = get_auth_session(session_id, initiator_user_id=self.initiator_user_id)
        if session is None:
            raise not_found("DRIVE_ACCOUNT_AUTH_SESSION_NOT_FOUND", "认证会话已失效")
        if session.method != "sms":
            raise bad_request("DRIVE_ACCOUNT_AUTH_METHOD_MISMATCH", "认证方式不匹配")
        result = session.adapter.send_sms()
        self.db.commit()
        return result if isinstance(result, dict) else {"ok": True, "message": str(result)}

    def submit_account_auth_code(self, session_id: str, code: str) -> dict[str, Any]:
        session = get_auth_session(session_id, initiator_user_id=self.initiator_user_id)
        if session is None:
            raise not_found("DRIVE_ACCOUNT_AUTH_SESSION_NOT_FOUND", "认证会话已失效")
        if session.method == "captcha":
            try:
                session.adapter.submit_captcha(code)
            except DriveAuthRequired as exc:
                delete_auth_session(session_id, initiator_user_id=self.initiator_user_id)
                new_session = create_auth_session(
                    initiator_user_id=self.initiator_user_id,
                    account_id=int(session.account_id),
                    drive_type=str(session.drive_type or ""),
                    method=exc.method,
                    adapter=exc.adapter or session.adapter,
                    payload=exc.payload,
                )
                return {
                    "done": False,
                    "account_id": int(session.account_id),
                    "drive_type": str(session.drive_type or ""),
                    "method": exc.method,
                    "session_id": new_session.session_id,
                    "payload": dict(exc.payload or {}),
                }
        elif session.method == "sms":
            session.adapter.submit_sms(code)
        else:
            raise bad_request("DRIVE_ACCOUNT_AUTH_METHOD_MISMATCH", "认证方式不匹配")
        delete_auth_session(session_id, initiator_user_id=self.initiator_user_id)
        account = self.db.get(DriveAccount, int(session.account_id))
        if account is None:
            raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "网盘账号不存在")
        update_drive_account(
            self.db,
            int(session.account_id),
            config=merge_runtime_account_config(account, session.adapter.export_runtime_config()),
        )
        self.db.commit()
        account = probe_drive_account(self.db, int(session.account_id), initiator_user_id=self.initiator_user_id)
        self.db.commit()
        self.db.refresh(account)
        return {"done": True, "account": serialize_drive_account(account)}

    def list_setting_domains(self) -> list[dict[str, str]]:
        return [
            {"key": "notifications", "label": "通知配置"},
            {"key": "task_scheduler", "label": "任务调度"},
            {"key": "probe_scheduler", "label": "账号探测调度"},
            {"key": "resource_sources", "label": "资源搜索源"},
            {"key": "tmdb", "label": "TMDB"},
            {"key": "openlist", "label": "OpenList"},
        ]

    def get_setting_domain(self, key: str) -> dict[str, Any]:
        if key == "notifications":
            item = get_or_create_notification_setting(self.db)
            current = get_runtime_notification_config(self.db)
            return {
                "key": key,
                "label": "通知配置",
                "values": {**dict(legacy_notify.DEFAULT_PUSH_CONFIG), **current},
                "default_values": dict(legacy_notify.DEFAULT_PUSH_CONFIG),
                "updated_at": _dump_dt(getattr(item, "updated_at", None)),
            }
        if key == "task_scheduler":
            item = get_or_create_task_scheduler_setting(self.db)
            return {"key": key, "label": "任务调度", "values": {"enabled": bool(item.enabled), "crontab": str(item.crontab), "timezone": str(item.timezone)}}
        if key == "probe_scheduler":
            item = get_or_create_drive_account_probe_scheduler_setting(self.db)
            return {
                "key": key,
                "label": "账号探测调度",
                "values": {
                    "enabled": bool(item.enabled),
                    "crontab": str(item.crontab),
                    "timezone": str(item.timezone),
                    "enabled_only": bool(item.enabled_only),
                    "sign_in_enabled": bool(getattr(item, "sign_in_enabled", False)),
                },
            }
        if key == "resource_sources":
            return {"key": key, "label": "资源搜索源", "values": {"sources": list_sources(self.db)}}
        if key == "tmdb":
            item = get_or_create_tmdb_setting(self.db)
            runtime = get_tmdb_runtime_config(item)
            values = load_tmdb_config(item)
            values["api_key"] = runtime.get("api_key") or ""
            return {"key": key, "label": "TMDB", "values": values}
        if key == "openlist":
            item = get_or_create_openlist_setting(self.db)
            values = load_openlist_config(item)
            values["token"] = str(getattr(item, "token", "") or "")
            return {"key": key, "label": "OpenList", "values": values}
        raise ValueError(f"unsupported setting domain: {key}")

    def update_setting_value(self, domain: str, field: str, value: Any) -> dict[str, Any]:
        if domain == "notifications":
            current = get_runtime_notification_config(self.db)
            current[str(field)] = value
            update_notification_setting(self.db, config=current)
        elif domain == "task_scheduler":
            payload = {field: value}
            update_task_scheduler_setting(self.db, **payload)
        elif domain == "probe_scheduler":
            payload = {field: value}
            update_drive_account_probe_scheduler_setting(self.db, **payload)
        elif domain == "resource_sources":
            source_key, _, source_field = field.partition(".")
            payload = {source_field: value}
            update_source(self.db, source_key, payload)
        elif domain == "tmdb":
            update_tmdb_setting(self.db, payload={field: value})
        elif domain == "openlist":
            update_openlist_setting(self.db, payload={field: value})
        else:
            raise ValueError(f"unsupported setting domain: {domain}")
        self.db.commit()
        return self.get_setting_domain(domain)

    def send_notification_test(self, title: str, content: str, channels: list[str] | None = None) -> list[dict[str, Any]]:
        config = get_runtime_notification_config(self.db)
        return send_test(title, content, config=config, channels=channels)

    def raw_notification_keys(self) -> list[str]:
        item = get_or_create_notification_setting(self.db)
        current = get_runtime_notification_config(self.db)
        saved = _loads(getattr(item, "config_json", None))
        return sorted({*legacy_notify.DEFAULT_PUSH_CONFIG.keys(), *saved.keys(), *current.keys()})
