"""Collect scoped evidence without treating transfer and library proofs as interchangeable."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import logging
import re
from types import SimpleNamespace

from sqlalchemy import select

from app.models.task_savepath_snapshot import TaskSavepathSnapshot
from app.services.canonical_episode_slot import anchored, replica_hash, verified_pairs, whole_row
from app.services.drama_gap_fill_library import (
    build_gap_fill_batch_context, _extract_episodes_from_manifest_rels, query_strm_scraped_confirmed_episodes,
)
from app.services.drama_migration_contracts import AnchorDecision, ProgressEvidence, ReplicaEvidence
from app.services.drama_progress_marks import mark_view, protected_route, read_controls, read_progress_marks
from app.services.drama_progress_reducer import ProgressDecision, reduce_progress
from app.services.drama_start_anchor import episode_floor, positive, task_extra
from app.services.task_savepath_snapshot import matching_snapshot, snapshot_episode_pairs

SHANGHAI = timezone(timedelta(hours=8))


class SearchCoverage(set):
    """Set-compatible bridge for search consumers that also need the dispatch decision."""

    decision: ProgressDecision | None = None


def aired_pairs(details, extra, anchor=AnchorDecision("none"), *, today=None):
    """Return real episode coordinates and whether the scoped catalogue is complete."""
    details = details or {}
    today = today or datetime.now(SHANGHAI).date()
    counts = {positive(s.get("season_number")): positive(s.get("episode_count"))
              for s in details.get("seasons") or () if isinstance(s, dict)}
    aired, seen = set(), set()
    complete = True
    for season in details.get("seasons_full") or ():
        if not isinstance(season, dict):
            complete = False
            continue
        sn = positive(season.get("season_number"))
        floor = episode_floor(extra, sn, anchor)
        if not floor:
            continue
        if sn in seen:
            complete = False
        seen.add(sn)
        numbers = set()
        for item in season.get("episodes") or ():
            if not isinstance(item, dict):
                complete = False
                continue
            ep = positive(item.get("episode_number"))
            if not ep or ep in numbers:
                complete = False
                continue
            numbers.add(ep)
            if ep < floor:
                continue
            try:
                air = date.fromisoformat(str(item.get("air_date")))
            except ValueError:
                complete = False
                continue
            if air <= today:
                aired.add((sn, ep))
        count = counts.get(sn) or positive(season.get("episode_count"))
        if not numbers or (count and count != len(numbers)):
            complete = False
    grouped = details.get("episode_group_id")
    last = {} if grouped else details.get("last_episode_to_air") or {}
    upper = max(0 if grouped else positive(details.get("number_of_seasons")), max(counts, default=0), max(seen, default=0),
                positive(last.get("season_number")) if isinstance(last, dict) else 0,
                positive(extra.get("target_season") or extra.get("season")))
    if upper > 10000:
        return frozenset(), False
    required = {sn for sn in range(1, upper + 1) if episode_floor(extra, sn, anchor)}
    if isinstance(last, dict):
        sn, ep = positive(last.get("season_number")), positive(last.get("episode_number"))
        if sn in required and ep >= episode_floor(extra, sn, anchor) and (sn, ep) not in aired:
            complete = False
    return frozenset(aired), bool(complete and required and seen == required)


def queued_pairs(extra):
    pending = set()
    for item in extra.get("pending_episode_share_queue") or ():
        if isinstance(item, dict):
            pending.add((positive(item.get("season")), positive(item.get("episode"))))
    gap = extra.get("gap_fill_v1") or {}
    slots = gap.get("slots") if isinstance(gap, dict) else None
    for key, item in (slots or {}).items() if isinstance(slots, dict) else ():
        if not isinstance(item, dict) or item.get("state") not in {"dispatched_pending_verify", "processing", "waiting_quality"}:
            continue
        match = re.fullmatch(r"S(\d+)E(\d+)", key, re.I)
        pending.add(tuple(map(int, match.groups())) if match else
                    (positive(item.get("season")), positive(item.get("episode"))))
    return frozenset(p for p in pending if all(p))


def history_pairs(task):
    try:
        history = json.loads(getattr(task, "transferred_history_json", None) or "[]")
    except (TypeError, ValueError):
        return frozenset()
    pairs = {(positive(h.get("season")), positive(h.get("episode"))) for h in history if isinstance(h, dict)
             and (h.get("content_variant") or "main") == "main"} if isinstance(history, list) else set()
    return frozenset(p for p in pairs if all(p))


def snapshot_replicas(snapshot, mapper, slots=()):
    """Preserve FIDs when present. Old snapshots only identify the account and episode."""
    if snapshot is None:
        return frozenset()
    files = json.loads(snapshot.files_json or "[]")
    if not isinstance(files, list) or any(not isinstance(item, dict) for item in files):
        raise ValueError("invalid snapshot")
    account = snapshot.drive_account_id
    groups = {}
    periods = {(r.season, r.period_raw) for r in slots if r.period_raw and r.account_id == account}
    for item in files:
        fid = item.get("saved_fid") or item.get("fid")
        if periods and not fid:
            # A legacy filename can encode both MMDD and 第N期. A verified slot
            # for that season/date already resolves this single physical file.
            token = re.search(r"(?i)S(\d+)[ ._-]*EP?(\d{4,8})(?!\d)", item.get("file_name") or "")
            if token and (int(token[1]), token[2]) in periods:
                continue
        key = replica_hash(account, fid) if anchored(account, fid) else f"snapshot:{account}"
        groups.setdefault(key, []).append(item)
    result = set()
    for key, rows in groups.items():
        subset = snapshot if len(rows) == len(files) else SimpleNamespace(
            files_json=json.dumps(rows), saved_latest_season=snapshot.saved_latest_season)
        result.update(ReplicaEvidence(pair, key) for pair in snapshot_episode_pairs(subset, mapper=mapper))
    return frozenset(result)


def index_replicas(rows, task=None):
    from app.services.canonical_episode_slot import work_key, anchored
    from app.services.drama_gap_fill_policy import CONFIRMED_LIBRARY_SOURCE_KINDS

    indexed, confirmed = set(), set()
    for row in rows:
        replicas = {ReplicaEvidence(pair, row.replica_hash) for pair in verified_pairs([row])}
        indexed.update(replicas)
        if (task and row.task_id == task.id and row.work_key == work_key(task)
                and row.verification_state == "verified" and anchored(row.account_id, row.fid)
                and row.source_kind.strip().lower() in CONFIRMED_LIBRARY_SOURCE_KINDS):
            confirmed.update(replicas)
    return frozenset(indexed), frozenset(confirmed)


def legacy_replicas(rows, mapper):
    result = set()
    for row in rows:
        if row.content_variant != "main" or row.season <= 0 or not whole_row(row):
            continue
        ep = mapper.episode(row.season, row.episode)
        if ep:
            result.add(ReplicaEvidence((row.season, ep), replica_hash(row.account_id, row.fid)))
    return frozenset(result)


def _strm_replicas(db, task, context, seasons):
    confirmed = set()
    for sn in seasons:
        scraped = query_strm_scraped_confirmed_episodes(db, task, season=sn, batch_context=context)
        tagged = _extract_episodes_from_manifest_rels(
            context.verified_manifest_rels.get(task.id, ()), season=sn, task=task)
        for label, episodes in (("scraped", scraped), ("manifest", tagged)):
            confirmed.update(ReplicaEvidence((sn, ep), label) for ep in episodes)
    return frozenset(confirmed)


def _legacy_display(summary, details, decision, extra, anchor):
    """Keep the old display for a single season with totals but no dated episode catalogue.

    Never promote inferred numbers to A, independent confirmation or dispatch.
    """
    last = details.get("last_episode_to_air") or {}
    if not isinstance(last, dict) or details.get("seasons_full") or details.get("episode_group_id"):
        return
    sn, end = positive(last.get("season_number")), positive(last.get("episode_number"))
    floor = episode_floor(extra, sn, anchor)
    if not floor or not floor <= end <= 9999 or sn != summary["saved_season"]:
        return
    saved = {ep for season, ep in decision.landed if season == sn}
    if not saved or (sn != 1 and not (extra.get("target_season") or extra.get("season") or extra.get("only_after_season") == sn)):
        return
    gaps = sorted(set(range(floor, end + 1)) - saved)
    summary.update(display_only=True, missing_episodes=gaps, behind_episodes=len(gaps), is_latest=not gaps)


def select_snapshot(task, snapshot, accounts):
    if not snapshot:
        return None, False
    name = str(getattr(task, "account_name", "") or "").strip()
    account = accounts.get(name)
    if name and (not account or not account.enabled or snapshot.drive_account_id != account.id):
        return None, True
    aid = task_extra(task).get("cross_drive_account_id")
    if aid and snapshot.drive_account_id != aid:
        return None, True
    return matching_snapshot(task, snapshot), False


def _movie_confirmed(task, result, account, snapshot, slots, manifest):
    from app.services.canonical_episode_slot import work_key
    from app.services.media_parser import is_video_filename

    if not account or not account.enabled:
        return False
    if result.get("_movie_tagged") or manifest:
        return True
    if any(row.task_id == task.id and row.work_key == work_key(task) and row.account_id == account.id
           and anchored(account.id, row.fid) and row.verification_state == "verified"
           and row.content_variant == "main" for row in slots):
        return True
    if not snapshot or snapshot.drive_account_id != account.id:
        return False
    try:
        history = json.loads(task.transferred_history_json or "[]")
        files = json.loads(snapshot.files_json or "[]")
    except (TypeError, ValueError) as exc:
        logging.getLogger(__name__).warning("Invalid movie evidence task_id=%s (%s)", task.id, type(exc).__name__)
        return False
    if not isinstance(history, list) or not isinstance(files, list):
        return False
    saved = {str(h["saved_fid"]) for h in history if isinstance(h, dict) and anchored(account.id, h.get("saved_fid"))
             and h.get("account_id", account.id) == account.id
             and h.get("account_name", account.name) == account.name
             and h.get("tmdb_id", task.tmdb_id) == task.tmdb_id}
    return any(isinstance(f, dict) and is_video_filename(f.get("file_name") or "")
               and str(f.get("saved_fid") or f.get("fid") or "") in saved for f in files)


class ProgressBatch:
    """One scoped read per source for a page, including the legacy/no-mark case."""

    def __init__(self, db, tasks, *, context=None):
        self.db = db
        ids = [task.id for task in tasks]
        self.controls = read_controls(db, ids)
        self.marks = read_progress_marks(db, ids)
        self.snapshots = {s.task_uid: s for s in db.scalars(select(TaskSavepathSnapshot).where(
            TaskSavepathSnapshot.task_uid.in_([t.task_uid for t in tasks if getattr(t, "task_uid", None)])))}
        self.context = context if context is not None else build_gap_fill_batch_context(db, tasks)
        self.slots = dict(self.context.v2_slots_by_task)
        self.legacy = {}
        from app.models.drama_episode_slot_v2 import DramaEpisodeSlotBackfillState as State, DramaEpisodeSlotConflict
        from app.services.drama_slot_v2_store import READY

        self.conflicts = set(db.scalars(select(DramaEpisodeSlotConflict.task_id).where(
            DramaEpisodeSlotConflict.task_id.in_(ids), DramaEpisodeSlotConflict.resolved.is_(False))))
        states = db.execute(select(State.task_id, State.status, State.conflict_count).where(State.task_id.in_(ids))).all()
        self.empty = {tid for tid, status, _ in states if status == "completed_empty" and tid in self.slots}
        self.degraded = {tid for tid, status, conflicts in states if conflicts or status not in READY or tid not in self.slots}
        for tid, control in self.controls.items():
            if control.read_route != "v2":
                self.slots.pop(tid, None)

    def enrich(self, task, result, details, extra, *, order_error=False):
        from app.services.drama_update_progress import EpisodeSlotMapper, resolve_saved_latest_episode_from_snapshot

        tid = task.id
        mark = mark_view(task, self.marks.get(tid))
        control = self.controls.get(tid)
        blocked = (tid in self.degraded or tid in self.conflicts or protected_route(task, control)
                   or (control is not None and tid not in self.slots and result.get("is_series", True)))
        account = self.context.accounts_by_name.get(getattr(task, "account_name", None))
        if account and (not account.enabled or account.runtime_status in {"offline", "invalid", "expired", "error"}):
            blocked = True
        snapshot, mismatch = select_snapshot(task, self.snapshots.get(getattr(task, "task_uid", None)),
                                             self.context.accounts_by_name)
        if not result.get("is_series", True):
            result["completion_blocked"] = bool(blocked or mismatch or mark.anchor.state != "none"
                                                or mark.state in {"conflict", "degraded", "retired_empty"})
            confirmed = not result["completion_blocked"] and _movie_confirmed(
                task, result, account, snapshot, self.slots.get(tid, ()), self.context.verified_manifest_rels.get(tid))
            result["progress_evidence"] = dict(library_confirmed=confirmed, auto_delete_allowed=confirmed)
            if confirmed:
                result["_confirmed_binding"] = (task.task_uid, task.tmdb_id, task.account_name, task.savepath)
            return
        mapper = EpisodeSlotMapper(details)
        try:
            saved = snapshot_replicas(snapshot, mapper, self.slots.get(tid, ()))
        except (TypeError, ValueError):
            saved = frozenset()
            blocked = True
        aired, complete = aired_pairs(details, extra, mark.anchor)
        history = history_pairs(task) | mark.history
        sn = result.get("active_season") or (max(aired)[0] if aired else None)
        watermark = mark.watermark or max(history, default=None)
        if order_error and watermark:
            sn = watermark[0]
        if snapshot and sn and not any(pair.pair[0] == sn for pair in saved):
            season, ep, _ = resolve_saved_latest_episode_from_snapshot(snapshot=snapshot, tmdb_season=sn, mapper=mapper)
            if season and ep:
                watermark = (season, ep)
        indexed, library = index_replicas(self.slots.get(tid, ()), task)
        if tid not in self.slots and tid in self.legacy:
            indexed = legacy_replicas(self.legacy[tid], mapper)
        elif tid not in self.slots and not mark.retired:
            indexed = frozenset(ReplicaEvidence(tuple(p), "lsdir_cache") for p in result.get("saved_season_episodes", ()))
        seasons = {p[0] for p in aired} | {r.pair[0] for r in saved | indexed}
        # A stale manifest without FIDs cannot disprove a physical deletion.
        retired_pairs = {r.pair for r in mark.retired}
        live_pairs = {i.pair for i in indexed - mark.retired}
        library |= frozenset(r for r in _strm_replicas(self.db, task, self.context, seasons)
                             if r.pair not in retired_pairs or r.pair in live_pairs)
        empty = (tid in self.empty and tid in self.slots) or mark.state == "retired_empty"
        evidence = ProgressEvidence(
            A=aired, S=saved, I=indexed, L=library, H=history, R=mark.retired, Q=queued_pairs(extra),
            aired_complete=complete, scope_verified=not mismatch and not order_error,
            evidence_available=bool(saved or indexed or library or snapshot or tid in self.slots),
        )
        ended = str((details or {}).get("status", "")).lower() in {"ended", "canceled"} or extra.get("ended") is True
        decision = reduce_progress(
            evidence, anchor=mark.anchor, extra=extra, ended=ended, completed_empty=empty,
            last_replica_retired=mark.state == "retired_empty", snapshot_epoch=mark.snapshot_epoch,
            retire_epoch=mark.retire_epoch, watermark=watermark,
            conflict=mismatch or mark.state == "conflict" or tid in self.conflicts,
            degraded=blocked or order_error or mark.state in {"degraded", "unknown"},
        )
        summary = decision.summary(sn)
        if (decision.state == "unknown" and not complete and not blocked and not order_error
                and not mark.retired and mark.state not in {"degraded", "unknown"}):
            _legacy_display(summary, details or {}, decision, extra, mark.anchor)
        summary.update(anchor_state=mark.anchor.state, in_flight=bool(evidence.Q), aired_complete=complete,
                       has_history=bool(history or watermark or decision.landed or mark.retired or empty),
                       library_saved=sorted(decision.library_saved))
        if not result.get("slots_verified") or not result.get("saved_episodes") or extra.get("pending_episode_share_queue"):
            summary["auto_delete_allowed"] = False
        result["progress_evidence"] = summary
        if summary["auto_delete_allowed"]:
            result["_confirmed_binding"] = (task.task_uid, task.tmdb_id, task.account_name, task.savepath)
        from app.services.drama_share_queue_policy import caught_up_and_idle

        summary["idle"] = caught_up_and_idle(dict(progress_evidence=summary, extra=extra))
        summary["auto_delete_allowed"] &= summary["idle"]
        if mismatch:
            result["_discard_snapshot"] = True
        result["completion_blocked"] = bool(blocked or mismatch or decision.state in
                                             {"anchor_pending", "conflict", "retired_empty"})
        result["anchor_pair"] = mark.anchor.pair
        if order_error:
            result.update(total_episodes=0, progress_percent=None, slots_verified=False)
        if complete and decision.state in {"partial", "library_lag", "complete", "caught_up"}:
            if result.get("total_source") == "episode_group":
                result["_group_missing"] = result.get("missing_season_episodes")
            result["missing_episodes"] = summary["missing_episodes"][:200]
            result["missing_season_episodes"] = [list(p) for p in sorted(decision.missing_cloud)]
        return decision


def search_coverage(db, task, mapper, pairs):
    """Reconcile the caller's scoped cache with independent snapshot/slot replicas."""
    from app.services.drama_cross_progress import active_account, filter_sources
    from app.services.drama_progress_index import query_drama_episode_progress_batch

    tid = task.id
    batch = ProgressBatch(db, [task])
    mark = mark_view(task, batch.marks.get(tid))
    snap = batch.snapshots.get(getattr(task, "task_uid", None))
    if batch.slots.get(tid) == [] and snap and not snap.drive_account_id and not mark.snapshot_epoch:
        # No account binding or generation proves this historical listing is
        # independent of the retired index. Keep it for display only.
        batch.snapshots.pop(task.task_uid)
    if active_account(task) or mark.state in {"conflict", "retired_empty"}:
        pairs.clear()
    elif mark.retired:
        pairs.difference_update(r.pair for r in mark.retired)
    if tid not in batch.slots:
        batch.legacy = query_drama_episode_progress_batch(db, [tid])
        filter_sources(db, [task], {}, batch.legacy)
    decision = batch.enrich(task, {}, mapper.details, task_extra(task))
    pairs.update(decision.landed)
    if isinstance(pairs, SearchCoverage) and (decision.state != "unknown" or tid in batch.marks
                                             or tid in batch.controls or tid in batch.degraded or snap):
        pairs.decision = decision
    # Only pre-migration tasks without reliable coverage need legacy history
    # protection. Never repopulate a retired v2 view from execution logs.
    return (tid in batch.slots or tid in batch.marks or tid in batch.controls or bool(active_account(task))
            or decision.state in {"anchor_pending", "conflict", "retired_empty"})


def merged_progress(progress, library):
    """Replace the unscoped snapshot projection, including stale account/retirement data."""
    summary = library["progress_evidence"]
    if library.get("_discard_snapshot"):
        progress = progress.model_copy(update=dict(snapshot_captured_at=None, segment_evidence=[]))
    episode = summary["saved_episode"]
    sn = summary["saved_season"]
    if sn == progress.tmdb_season and episode and progress.tmdb_episode and summary["aired_complete"]:
        episode = min(episode, progress.tmdb_episode)
    return progress.model_copy(update=dict(
        available=bool(episode), slots_verified=bool(library.get("slots_verified") and
                                                     (summary["aired_complete"] or summary.get("display_only"))),
        saved_season=sn if episode else None, saved_episode=episode,
        is_latest=summary["is_latest"], behind_episodes=summary["behind_episodes"],
        missing_episodes=summary["missing_episodes"], pending_import=summary["pending_import"],
        library_confirmed=summary["library_confirmed"], auto_delete_allowed=summary["auto_delete_allowed"],
        transfer_candidates=summary["transfer_candidates"], progress_evidence=summary,
        reason=summary["reason"] or (None if episode else progress.reason),
    ))


def completion_blocker(db, task, library, extra, media_type):
    """Read the current control in the caller's transaction before authorizing a stop/delete."""
    from app.models.drama_episode_slot_v2 import DramaEpisodeSlotBackfillState as State, DramaEpisodeSlotConflict
    from app.services.drama_slot_v2_store import READY

    control = read_controls(db, [task.id], for_write=True).get(task.id)
    from app.services.drama_slot_cutover_fence import Lease, now
    if db.scalar(select(Lease.lease_id).where(Lease.task_id == task.id, Lease.task_uid == task.task_uid,
                                              Lease.lease_until <= now()).limit(1)):
        return "上次写入结果待目录核对，已保留任务"
    if protected_route(task, control):
        return "任务正在切流或已降级，已保留任务"
    state = db.get(State, task.id, populate_existing=True)
    if state and (state.status not in READY or state.conflict_count or state.schema_version != 1):
        return "索引迁移或冲突尚未解决，已保留任务"
    if db.scalar(select(DramaEpisodeSlotConflict.id).where(
            DramaEpisodeSlotConflict.task_id == task.id, DramaEpisodeSlotConflict.resolved.is_(False)).limit(1)):
        return "仍有未处理的集号冲突，已保留任务"
    if extra.get("pending_episode_share_queue") or queued_pairs(extra):
        return "仍有在途转存，已保留任务"
    if not library.get("progress_evidence", {}).get("auto_delete_allowed"):
        return "尚未独立确认入库，已保留任务"
    return ""
