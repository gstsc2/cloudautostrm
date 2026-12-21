"""Keyset reads and transaction ownership for scheduled drama searches."""
from __future__ import annotations

from contextlib import nullcontext

from sqlalchemy import select
from sqlalchemy.orm import load_only, raiseload

from app.db.session import SessionLocal
from app.models.task import Task
from app.services.drama_update_progress import compute_task_library_progress, resolve_tasks_library_progress_batch


def library_progress(db, task, extra, detail, video_rows, acc_id_by_name):
    tid = int(getattr(task, "id", 0) or 0)
    if tid and (detail is not None or video_rows is None or acc_id_by_name is None or _tracked(db, tid)):
        payloads = {("tv", task.tmdb_id): detail} if detail else {}
        return resolve_tasks_library_progress_batch(
            db, [task], tmdb_payload_map=payloads, extra_by_task_id={tid: extra},
        ).get(tid, {})
    return compute_task_library_progress(
        task=task, tmdb_payload=detail, extra=extra, video_rows=video_rows or [],
        acc_id_by_name=acc_id_by_name or {},
    )


def _tracked(db, tid):
    from app.models.drama_episode_slot_v2 import DramaEpisodeSlotBackfillState
    from app.models.drama_progress_mark import DramaProgressMark
    return db.get(DramaEpisodeSlotBackfillState, tid) is not None or db.get(DramaProgressMark, tid) is not None


def schedule_context(data):
    """Use the same language and detail as the weekday precheck, without a second refresh."""
    import json
    from app.services.tmdb_cache import _get_cache_row, _get_runtime_tmdb_config
    from app.services.drama_share_queue_policy import clearly_ended

    tid, tmdb_id = data.get("task_id"), data.get("tmdb_id")
    if not tid or not data.get("task_uid"):
        return data
    with SessionLocal() as db:
        task = db.scalar(select(Task).options(raiseload(Task.executions)).where(
            Task.id == tid, Task.task_uid == data["task_uid"]))
        if not task or task.tmdb_id != tmdb_id:
            return data
        media = task.tmdb_media_type or "tv"
        row, details = None, data.get("_schedule_detail")
        if details is None and tmdb_id:
            _, _, language, poster_language = _get_runtime_tmdb_config(db)
            row = _get_cache_row(db, media_type=media, tmdb_id=tmdb_id, language=language,
                                 poster_language=poster_language)
            details = json.loads(row.payload_json or "{}") if row else {}
        if not isinstance(details, dict):
            return data
        context = dict(data, tmdb_details=details, tmdb_status=data.get("tmdb_status") or details.get("status")
                       or getattr(row, "status", None), tmdb_next_air_date=data.get("tmdb_next_air_date")
                       or getattr(row, "next_episode_air_date", None))
        # Avoid network-backed episode-order resolution in the scheduler.
        if (clearly_ended(context) or data.get("initial_catchup_pending")) and task.episode_order_mode == "aired":
            result = resolve_tasks_library_progress_batch(
                db, [task], {(media, tmdb_id): details}, {tid: data.get("extra") or {}}, orders={},
            )[tid]
            context["progress_evidence"] = result.get("progress_evidence")
            if (context["progress_evidence"] or {}).get("has_history"):
                data["initial_catchup_pending"] = context["initial_catchup_pending"] = False
                if data.get("auto_runweek_reason") == "首次补库":
                    data["auto_runweek_reason"] = None
            if media == "movie" and not result.get("completion_blocked"):
                context["subscription_completed"] = bool(result.get("saved_files_count") or data.get("transferred_history"))
        return context


def read_session(caller):
    return nullcontext(caller) if caller is not None else SessionLocal()


def candidates(caller, get_config):
    """Never keep the scheduler's page session alive while running a search."""
    statement = select(Task).options(raiseload(Task.executions)).where(
        Task.enabled.is_(True), Task.task_type == "drama",
    )
    page_query = statement.options(load_only(Task.id, Task.extra_json)) if caller is None else statement
    last = 0
    while True:
        with read_session(caller) as reader:
            page = reader.scalars(page_query.where(Task.id > last).order_by(Task.id).limit(64)).all()
            if not page:
                return
            last = page[-1].id
            selected = [row for row in page if get_config(row).get("enabled")]
        for row in selected:
            if caller is not None:
                yield caller, row
                continue
            with SessionLocal() as worker:
                worker.expire_on_commit = False
                worker.info.update(short_worker_reads=True, scheduled_drama_search=True)
                task = worker.scalar(statement.where(Task.id == row.id))
                if task is not None and get_config(task).get("enabled"):
                    yield worker, task


def reload_task(db, task_id):
    return db.scalar(select(Task).options(raiseload(Task.executions)).where(Task.id == task_id))


def finish_preparation(db):
    """Only the scheduler owns this transaction. Preserve uncommitted state in API callers."""
    if getattr(db, "info", {}).get("scheduled_drama_search") and db.in_transaction():
        db.commit()


def fetch_with_budget(db, factory, fetch, run, deadline, **params):
    from app.core.deadline import remaining_seconds

    params["deadline_sec"] = max(0, remaining_seconds(deadline) * 0.9)
    if factory is None:
        # A single-connection database cannot move to a different thread. Providers
        # enforce their own timeout and only the synchronous collector touches SQL.
        return fetch(db, session_factory=None, persist_tokens=False, **params), None
    return run(lambda: fetch(None, session_factory=factory, **params), deadline_mono=deadline)


def preview_with_budget(db, factory, preview, run, url, budget):
    from time import monotonic

    options = dict(max_workers=1, per_item_timeout_s=min(5.0, budget), total_budget_s=budget)
    if factory is None:
        return preview(db, [url], **options), None

    def worker():
        with factory() as reader:
            return preview(reader, [url], **options)

    return run(worker, deadline_mono=monotonic() + budget)
