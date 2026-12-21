"""Policies shared by drama search, scheduling and queue consumption."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from app.services.drama_update_progress import EpisodeSlotMapper, _episode_floor, missing_episode_pairs
from app.services.drama_start_anchor import positive, value

logger = logging.getLogger(__name__)


def missing_slots(saved: set[tuple[int, int]], extra: dict, *, decision=None, anchor=None) -> set[tuple[int, int]] | None:
    """Only landed episodes establish coverage. None means no history, not a complete season."""
    decision = decision or getattr(saved, "decision", None)
    if decision is not None:
        return decision.dispatchable.difference(saved)
    if anchor and anchor.state not in {"none", "verified"}:
        return set()
    if not saved:
        return None
    from app.services.drama_progress_evidence import queued_pairs

    floors = {sn: floor for sn in {sn for sn, _ in saved} if (floor := _episode_floor(extra, sn, anchor))}
    gaps = missing_episode_pairs({pair for pair in saved if pair[0] in floors}, floor_by_season=floors)
    return gaps - queued_pairs(extra)


def preview_slots(pairs, mapper: EpisodeSlotMapper):
    return {(sn, mapped) for sn, ep in pairs if (mapped := mapper.episode(sn, ep))}


def unsafe_unknown_4k(cur_res, new_res, new_bytes, cur_single, new_single) -> bool:
    return cur_res >= 4 and new_res == 1 and (
        new_bytes == 0 or (cur_single > 0 and new_single < cur_single * 0.45)
    )


def protect_bundle(current_files: int, new_files: int, *, healthy: bool, media_type: str) -> bool:
    return healthy and media_type != "movie" and current_files >= 3 and new_files == 1


def queue_entry(item: dict, *, promote: bool = False, now_utc: datetime | None = None) -> dict:
    return {
        "url": item["url"], "passcode": str(item.get("passcode") or ""),
        "season": int(item["season"]), "episode": int(item["episode"]),
        "title": str(item.get("title") or item.get("taskname") or ""),
        "queued_at": (now_utc or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "promote": promote,
    }


def merge_queue(extra: dict, additions: list[dict], *, protect: bool, max_items: int = 12) -> None:
    """Keep unconsumed slots first. A newer URL for the same slot refreshes its ticket."""
    by_slot = {}
    previous = extra.get("pending_episode_share_queue")
    for item in [*(previous if isinstance(previous, list) else []), *additions]:
        if not isinstance(item, dict) or not item.get("url"):
            continue
        sn, ep = item.get("season"), item.get("episode")
        if not (str(sn).isdigit() and str(ep).isdigit() and int(sn) and int(ep)):
            continue
        key = int(sn), int(ep)
        by_slot[key] = dict(item, promote=False) if protect else item
    if by_slot:
        extra["pending_episode_share_queue"] = list(by_slot.values())[:max_items]


def retain_untransferred_single(current: dict, saved: set, extra: dict) -> list[dict]:
    """A displaced single may still be awaiting its first transfer."""
    if current["files"] != 1 or not current["shareurl"] or len(current["episode_pairs"]) != 1:
        return []
    sn, ep = current["episode_pairs"][0]
    decision = getattr(saved, "decision", None)
    if decision and (sn, ep) not in decision.dispatchable:
        return []
    floor = _episode_floor(extra, sn)
    if not floor or ep < floor or (sn, ep) in saved:
        return []
    return [queue_entry(dict(url=current["shareurl"], season=sn, episode=ep))]


def parse_iso_utc(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        logger.debug("parse auto_search timestamp %r failed: %s", raw, exc)
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def clearly_ended(data):
    details = data.get("tmdb_details") or data.get("tmdb_detail") or {}
    status = str(data.get("tmdb_status") or value(details, "status") or "").strip().lower()
    movie = (data.get("tmdb_media_type") or (data.get("extra") or {}).get("media_type")) == "movie"
    return data.get("tmdb_is_ended") is True or status in {"ended", "canceled"} or (movie and status == "released")


def airs_today(data, now: datetime) -> bool:
    sh = timezone(timedelta(hours=8))
    today = now.astimezone(sh).date().isoformat() if now.tzinfo else now.date().isoformat()
    if data.get("tmdb_next_air_date") == today:
        return True
    for source in (data, data.get("tmdb_details"), data.get("tmdb_detail")):
        if not isinstance(source, dict):
            continue
        if any(value(source.get(key), "air_date") == today for key in ("next_episode_to_air", "last_episode_to_air")):
            return True
        for season in source.get("seasons_full") or source.get("tmdb_tv_seasons_full") or ():
            if any(value(ep, "air_date") == today for ep in value(season, "episodes") or ()):
                return True
    return False


def _upgrade_due(data, now):
    """Mirror the existing 48-hour upgrade window using preloaded library metadata."""
    policy = data.get("effective_quality_policy")
    if not value(policy, "enabled") or value(policy, "mode") not in {"upgrade", "wait_then_upgrade"}:
        return False
    from app.services.drama_quality_policy import QUALITY_LABEL_TO_RANK

    cutoff = QUALITY_LABEL_TO_RANK.get(value(policy, "cutoff_quality"), 4)
    recent = now - timedelta(hours=48)
    for versions in (data.get("library_existing_episodes_detailed") or {}).values():
        if not versions:
            continue
        best = max(versions, key=lambda v: (positive(value(v, "resolution_rank")), positive(value(v, "size"))))
        ingested = parse_iso_utc(value(best, "ingested_at"))
        if ingested and ingested >= recent and positive(value(best, "resolution_rank")) < cutoff:
            return True
    return False


def finished_and_idle(data, now=None):
    """Require positive catch-up evidence, including for manual tasks with no weekdays."""
    return clearly_ended(data) and caught_up_and_idle(data) and not _upgrade_due(data, now or datetime.now(timezone.utc))


def caught_up_and_idle(data):
    extra = data.get("extra") or {}
    progress = data.get("drama_update_progress") or {}
    summary = data.get("progress_evidence") or value(progress, "progress_evidence") or {}
    if summary.get("state") in {"unknown", "anchor_pending", "new", "retired_empty", "partial", "conflict"} and not (
            summary.get("display_only") and summary.get("is_latest")):
        return False
    for source in (data, progress, summary, extra, data.get("quality_state"), extra.get("quality_state")):
        if any(value(source, key) for key in (
            "missing_episodes", "missing_season_episodes", "pending_missing_episodes", "missing_cloud",
            "pending_episode_share_queue", "in_flight", "pending_episodes", "pending_upgrades",
            "quality_upgrade_backlog", "manual_full_upgrade", "pending_upgrade_rename",
        )) or positive(value(source, "behind_episodes")) or value(source, "is_latest") is False:
            return False
    slots = value(extra.get("gap_fill_v1"), "slots") or {}
    if isinstance(slots, dict) and any(value(slot, "state") != "confirmed" or value(slot, "deferred_upgrade_candidate")
                                       for slot in slots.values()):
        return False
    if (summary.get("state") in {"caught_up", "complete", "library_lag"} or data.get("subscription_completed") is True
            or summary.get("display_only") and summary.get("is_latest")):
        return True
    for source in (progress, data):
        if value(source, "available") is False or value(source, "slots_verified") is False:
            continue
        if value(source, "is_latest") is True or value(source, "caught_up") is True:
            return True
        if positive(value(source, "saved_episodes")) >= positive(value(source, "total_episodes")) > 0:
            return True
    return False


def landed_episodes(library, season):
    summary = library.get("progress_evidence") or {}
    if summary.get("state") in {"partial", "library_lag", "complete", "caught_up"}:
        return {ep for key in ("library_saved", "pending_import_pairs")
                for sn, ep in summary.get(key) or () if sn == season}
    if not summary and library.get("slots_verified"):
        return {ep for sn, ep in library.get("saved_season_episodes") or () if sn == season}
    return set()


def season_target(task, details):
    from app.services.drama_share_repair_gates import resolve_effective_target_season
    from app.services.resource_share_identity import extract_explicit_target_season

    target = resolve_effective_target_season(task, extract_explicit_target_season(task))
    if target is None:
        return None, positive(details.get("number_of_episodes"))
    for key in ("seasons", "seasons_full"):
        for season in details.get(key) or ():
            if positive(value(season, "season_number")) == target and positive(value(season, "episode_count")):
                return target, positive(value(season, "episode_count"))
    last = details.get("last_episode_to_air") or {}
    if positive(value(last, "season_number")) == target:
        return target, positive(value(last, "episode_number"))
    return target, 0


def last_finished_start(db, task_id):
    """An earlier start cannot consume a switch made during that execution."""
    from sqlalchemy import select
    from app.models.task_execution import TaskExecution

    return db.scalar(select(TaskExecution.started_at).where(
        TaskExecution.task_id == task_id, TaskExecution.status.in_(("success", "failed", "partial"))
    ).order_by(TaskExecution.started_at.desc()).limit(1))


def auto_runweek_bypass(task_data: dict, now: datetime) -> str | None:
    evidence = task_data.get("progress_evidence") or {}
    if task_data.get("initial_catchup_pending") and not (evidence.get("has_history") or task_data.get("transferred_history")):
        return "首次补库"
    extra = task_data.get("extra") or {}
    state = task_data.get("quality_state") or extra.get("quality_state") or {}
    pending = state.get("pending_episodes") if isinstance(state, dict) else None
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    if isinstance(pending, dict):
        for entry in pending.values():
            deadline = parse_iso_utc(entry.get("wait_deadline")) if isinstance(entry, dict) else None
            if deadline and deadline <= now:
                return "画质等待到期"
    queue = extra.get("pending_episode_share_queue")
    if isinstance(queue, list) and queue:
        return "待补存单集"
    cfg = extra.get("auto_search")
    diff = cfg.get("last_switch_diff") if isinstance(cfg, dict) else None
    switched = parse_iso_utc(diff.get("switched_at")) if isinstance(diff, dict) else None
    last = parse_iso_utc(task_data.get("last_non_skipped_at"))
    if switched and (last is None or switched > last):
        return "换链后首次转存"
    return None


def transfer_after_commit(db, task_ids: list[int]) -> None:
    """Collect IDs per transaction. Savepoint commits must not start transfers."""
    from sqlalchemy import event

    if not task_ids:
        return
    key = "drama_search_transfer_ids"
    if key not in db.info:
        db.info[key] = {}

        @event.listens_for(db, "after_commit")
        def release(session):
            tx = session.get_nested_transaction() or session.get_transaction()
            pending = session.info[key]
            ids = pending.pop(tx, [])
            if not ids:
                return
            if tx.parent is not None:
                pending.setdefault(tx.parent, []).extend(ids)
                return
            try:
                _submit_transfers(list(dict.fromkeys(ids)))
            except Exception:
                logger.exception("搜源后转存调度失败 task_ids=%s", ids)

        @event.listens_for(db, "after_transaction_end")
        def discard(session, transaction):
            session.info[key].pop(transaction, None)

    tx = db.get_nested_transaction() or db.get_transaction()
    db.info[key].setdefault(tx, []).extend(task_ids)


def _submit_transfers(task_ids: list[int]) -> None:
    from app.services.background_jobs import background_job_manager
    from app.services.tasks import skip_drama_background_jobs, trigger_async_initial_run_for_task

    if skip_drama_background_jobs():
        return

    def dispatch(ctx):
        for index, tid in enumerate(task_ids):
            if ctx.cancelled or (index and ctx.cancel_event.wait(2.0)):
                return
            trigger_async_initial_run_for_task(tid)

    background_job_manager.submit("drama_search_dispatch", dispatch, name="搜源后错峰转存", max_concurrency=1)
