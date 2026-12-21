"""Positive identity proof shared by subscription and fallback binding."""
import logging
import re
from types import SimpleNamespace

from sqlalchemy import select

from app.models.task import Task
from app.services.drama_gap_fill_library import matches_library_work
from app.services.drama_start_anchor import source_pair
from app.services.share_preview_outcome import is_preview_usable_for_binding

logger = logging.getLogger(__name__)


def manual_locked(db, task):
    from app.services.drama_share_repair_gates import manual_search_locked

    if manual_search_locked(task):
        return True
    row = db.execute(select(Task.shareurl, Task.extra_json).where(Task.id == task.id)).first()
    return not row or manual_search_locked(row)


def verified_preview(item, title, *, media_type="tv", season=None, tmdb_id=None, landed=None):
    from app.services.drama_share_repair_gates import _is_verified_main_video_name, verify_commit_identity
    from app.services import drama_variety as variety

    if not is_preview_usable_for_binding(item) or not title:
        return False
    work = SimpleNamespace(taskname=title, tmdb_id=tmdb_id)
    latest = getattr(item, "latest_video", None)
    names = [getattr(latest, "name", None), *(getattr(item, "sample_names", None) or ())]
    folders = [getattr(item, "share_title", None), *(getattr(item, "root_dir_names", None) or ())]
    for name in filter(None, names):
        if (not _is_verified_main_video_name(name, media_type=media_type)
                or variety.preview_excluded(item, name) or (landed is not None and name not in landed)):
            continue
        if not matches_library_work(work, name) and not (
            re.match(r"(?i)^(?:S\d+|EP?\d+|第\d+[集期]|\d+[\s._-])", name)
            and any(matches_library_work(work, s) for s in folders if s)
        ):
            continue
        pair = source_pair(dict(file_name=name)) or getattr(item, "latest_episode_pair", None)
        sn, ep = pair or (getattr(latest, "season", None), getattr(latest, "episode", None))
        if media_type != "movie" and season is not None and sn != season:
            continue
        if verify_commit_identity(
            tmdb_names=[title], suggestion_title=title, preview=item, media_type=media_type,
            expected_season=season, candidate_season=sn, candidate_episode=ep or variety.period_of(name),
        ).verified:
            return True
    return False


class PreparedShare(str):
    """In-process proof only. Never trust a serialized URL as prevalidated."""

    def __new__(cls, url, title, media_type, season, tmdb_id):
        result = super().__new__(cls, url)
        result.identity = (title, media_type, season, tmdb_id)
        return result


class PreviewUnavailable(RuntimeError):
    """An incomplete probe must never consume a subscription cursor."""


def preview_candidate(db, urls, title, *, season=None, account_name=None, media_type="tv", tmdb_id=None):
    from app.schemas.task_browse import SharePreviewBatchIn
    from app.services.share_preview_batch import preview_share_batch
    from app.services.subscription_source_health import scope

    if not urls:
        return None
    try:
        with scope(db) as reader:
            payload = SharePreviewBatchIn(shareurls=list(dict.fromkeys(urls))[:50], account_name=account_name)
            out, _ = preview_share_batch(reader, payload)
        by_url = {item.shareurl: item for item in out.items}
        for url in payload.shareurls:
            if url in by_url and verified_preview(by_url[url], title, media_type=media_type,
                                                   season=season, tmdb_id=tmdb_id):
                return PreparedShare(url, title, media_type, season, tmdb_id)
    except Exception as exc:
        raise PreviewUnavailable("分享预览暂不可用，请稍后重试") from exc
    for url in payload.shareurls:
        item = by_url.get(url)
        if (not item or not item.preview_complete or item.preview_state not in
                {"complete", "confirmed_invalid", "content_defect"} or
                (item.preview_state == "complete" and not item.ok)):
            raise PreviewUnavailable("分享预览不完整，请稍后重试")
    return None


def preview_keywords(db, batch, account_name):
    from app.schemas.task_browse import SharePreviewBatchIn
    from app.services.share_preview_batch import preview_share_batch
    from app.services.subscription_source_health import scope

    names = {i["shareurl"]: i["taskname"] for i in batch.items}
    urls = list(names)
    for offset in range(0, len(urls), 50):
        with scope(db) as reader:
            payload = SharePreviewBatchIn(shareurls=urls[offset:offset + 50], account_name=account_name)
            out, _ = preview_share_batch(reader, payload)
        for item in out.items:
            title = names.get(item.shareurl)
            if title and verified_preview(item, title):
                batch.shares[item.shareurl] = (PreparedShare(item.shareurl, title, "tv", None, None), None)
