"""订阅 / 求片自动派生追剧任务（`tasks`）联动服务。"""

from __future__ import annotations

import logging
import re
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.drive_account import DriveAccount
from app.models.task import Task

logger = logging.getLogger(__name__)


def _sanitize_dirname(title: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', " ", str(title or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned[:120] or "未命名"


def _pick_default_account_name(db: Session, preferred: str | None = None) -> str | None:
    if preferred and preferred.strip():
        return preferred.strip()
    row = db.scalars(
        select(DriveAccount)
        .where(DriveAccount.enabled.is_(True))
        .order_by(DriveAccount.is_default.desc(), DriveAccount.id.asc())
    ).first()
    return row.name if row is not None else None


def _search_shareurl_for_title(db: Session, title: str) -> tuple[str | None, str | None]:
    try:
        from app.services import resource_search

        results, _updated, msg = resource_search.fetch_task_suggestions(db, title, 0, filter_invalid=True)
        for item in results or []:
            url = str((item or {}).get("shareurl") or "").strip()
            if url:
                return url, None
        if msg and "搜索源异常" in str(msg):
            logger.warning("订阅自动检索分享链接源异常 title=%s detail=%s", title, msg)
            return None, str(msg)
    except Exception as exc:
        logger.warning("自动检索分享链接失败 title=%s err=%s", title, exc)
        return None, str(exc)
    return None, None


def ensure_drama_task_for_media(
    db: Session,
    *,
    title: str,
    media_type: str = "tv",
    tmdb_id: int | None = None,
    shareurl: str | None = None,
    savepath: str | None = None,
    account_name: str | None = None,
    auto_search_share: bool = True,
) -> tuple[Task | None, str]:
    """按 TMDB ID 或标题幂等查找或创建追剧任务。

    返回 `(task, action)`，其中 `action` 为 `"reused"` / `"created"` / `"no_shareurl"`。
    """
    norm_title = str(title or "").strip()
    if not norm_title:
        return None, "invalid_title"
    norm_type = "movie" if str(media_type or "").strip().lower() == "movie" else "tv"

    existing: Task | None = None
    if tmdb_id:
        existing = db.scalars(
            select(Task).where(Task.tmdb_id == int(tmdb_id), Task.tmdb_media_type == norm_type)
        ).first()
    if existing is None:
        existing = db.scalars(select(Task).where(Task.taskname == norm_title)).first()
    if existing is not None:
        return existing, "reused"

    resolved_url = str(shareurl or "").strip()
    search_err: str | None = None
    if not resolved_url and auto_search_share:
        resolved_url, search_err = _search_shareurl_for_title(db, norm_title)
        resolved_url = resolved_url or ""
    if not resolved_url:
        return None, (f"search_error:{search_err}" if search_err else "no_shareurl")

    safe_dir = _sanitize_dirname(norm_title)
    default_root = "/媒体库/电影" if norm_type == "movie" else "/媒体库/电视剧"
    resolved_savepath = str(savepath or "").strip() or f"{default_root}/{safe_dir}"
    resolved_account = _pick_default_account_name(db, account_name)

    task = Task(
        task_uid=uuid.uuid4().hex[:16],
        task_type="drama",
        taskname=norm_title[:255],
        shareurl=resolved_url,
        savepath=resolved_savepath[:255],
        account_name=resolved_account,
        tmdb_id=int(tmdb_id) if tmdb_id else None,
        tmdb_media_type=norm_type,
        enabled=True,
    )
    db.add(task)
    db.flush()
    return task, "created"
