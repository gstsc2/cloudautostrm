"""Revoke only confirmed identities, then repair the lossy v1 projection."""
import json
import logging
import posixpath
from types import SimpleNamespace

from sqlalchemy import inspect
from app.models.drive_account import DriveAccount
from app.models.task import Task
from app.models.task_savepath_snapshot import TaskSavepathSnapshot as Snapshot

from sqlalchemy import delete, or_, select
from app.services.drama_migration_contracts import ReplicaEvidence

from app.core.path_utils import escape_like
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as Cache
from app.services.canonical_episode_slot import episode_numbers, replica_hash
from app.services.drama_slot_v2_projection import project_legacy
from app.services.drama_slot_cutover_fence import guard_writer, touch
from app.services.drama_slot_v2_store import Conflict, Legacy, Slot, lock_state


def _path_matches(path, chunk, expected, fid):
    return any((path == p and (not expected.get(p) or expected[p] == fid))
               or (not expected.get(p) and path.startswith(p + "/")) for p in chunk)


def _path_rows(db, model, account_id, paths, expected):
    for offset in range(0, len(paths), 50):
        chunk = paths[offset:offset + 50]
        descendants = [model.full_path.like(escape_like(p) + "/%", escape="\\")
                       for p in chunk if not expected.get(p)]
        stmt = select(model.id, model.fid, model.full_path).where(
            model.account_id == account_id, or_(model.full_path.in_(chunk), *descendants))
        if model is Slot:
            stmt = stmt.add_columns(Slot.task_id)
        else:
            stmt = stmt.where(model.is_dir.is_(False))
        for row in db.execute(stmt):
            if _path_matches(row.full_path, chunk, expected, row.fid):
                yield row


def _chunks(values):
    values = sorted(values)
    for offset in range(0, len(values), 400):
        yield values[offset:offset + 400]


def _snapshot_matches(db, account_id, ids, paths, expected, *, tid=None):
    """Discover by account, then repeat under the task fence before changing evidence."""
    from app.services.task_savepath_snapshot import matching_snapshot

    stmt = select(Task.id, Task.savepath, Snapshot).join(Snapshot, Task.task_uid == Snapshot.task_uid).where(
        Snapshot.drive_account_id == account_id, Task.task_type == "drama",
        or_(Task.account_name.is_(None), Task.account_name == "",
            Task.account_name == select(DriveAccount.name).where(DriveAccount.id == account_id).scalar_subquery()))
    if tid is None:
        stmt = stmt.execution_options(yield_per=32)
    else:
        stmt = stmt.where(Task.id == tid).with_for_update().execution_options(populate_existing=True)
    for row in db.execute(stmt):
        snap = matching_snapshot(row, row[2])
        if not snap:
            continue
        try:
            items = json.loads(snap.files_json)
        except (TypeError, ValueError):
            logging.getLogger(__name__).warning("Invalid snapshot for task %s during retirement", row.id)
            continue
        if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
            continue
        hit, kept, stale = [], [], False
        for item in items:
            fid = str(item.get("saved_fid") or item.get("fid") or "").strip()
            path = item.get("full_path") or posixpath.join(
                snap.savepath, item.get("relative_dir") or "", item.get("file_name") or "")
            path = posixpath.normpath(path)
            # Only the matching legacy path is ambiguous. A different known FID is a replacement.
            ambiguous = not fid and path in paths and bool(expected.get(path) or ids)
            stale |= ambiguous
            matched = ambiguous or (fid and fid in ids) or _path_matches(path, paths, expected, fid)
            (hit if matched else kept).append(item)
        if hit:
            yield row.id, snap, hit, kept, stale


def _retire_snapshot(db, tid, account_id, ids, paths, expected, retired):
    from app.services.drama_progress_evidence import snapshot_replicas

    for _, snap, hit, kept, stale in _snapshot_matches(db, account_id, ids, paths, expected, tid=tid):
        removed = SimpleNamespace(files_json=json.dumps(hit), drive_account_id=account_id,
                                  saved_latest_season=snap.saved_latest_season)
        retired.update(snapshot_replicas(removed, None))
        # Drop obsolete watermarks as well. A legacy reader must not recover a removed file.
        snap.files_json = json.dumps(kept, ensure_ascii=False)
        snap.file_count = len(kept)
        snap.total_size = None if kept else 0
        live = snapshot_replicas(snap, None)
        latest = max((r.pair for r in live), default=(None, None))
        snap.saved_latest_season, snap.saved_latest_episode = latest
        snap.saved_latest_name = None
        return len(hit), bool(live), stale
    return 0, False, False


def _discover(db, account_id, ids, paths, expected):
    """Nonlocking discovery only. Recheck identities after locking all task states."""
    cached, unbound, tasks = {}, set(), set()
    for row in _path_rows(db, Cache, account_id, paths, expected):
        ids.add(row.fid)
        cached[row.id] = row.fid
    for row in _path_rows(db, Slot, account_id, paths, expected):
        if row.fid:
            ids.add(row.fid)
        else:
            unbound.add(row.full_path)
            tasks.add(row.task_id)
    ids.discard("")
    for chunk in _chunks(ids):
        for model in (Slot, Legacy, Conflict):
            stmt = select(model.task_id, model.fid).where(model.account_id == account_id, model.fid.in_(chunk))
            if model is Conflict:
                stmt = stmt.where(Conflict.resolved.is_(False))
            tasks.update(tid for tid, fid in db.execute(stmt) if fid in ids)
        # FID-only entries and paths can appear together in the same event.
        stmt = select(Cache.id, Cache.fid, Cache.full_path).where(Cache.account_id == account_id,
                     Cache.is_dir.is_(False), Cache.fid.in_(chunk))
        for key, fid, path in db.execute(stmt):
            if fid in ids:
                cached[key] = fid
                if path and path not in paths:
                    paths.append(path)
                    expected[path] = fid
    snapshots = set()
    if inspect(db.connection()).has_table(Snapshot.__tablename__):
        snapshots.update(tid for tid, *_ in _snapshot_matches(db, account_id, ids, paths, expected))
    return sorted(tasks | snapshots), unbound, cached, snapshots


def _delete(db, model, account_id, keys):
    for batch in _chunks(keys):
        db.execute(delete(model).where(model.account_id == account_id, model.id.in_(batch)))


def _evict_cache(db, account_id, cached):
    # A refresh can replace a file at the same path while discovery waits for State.
    for batch in _chunks(cached):
        stmt = select(Cache.id, Cache.fid).where(Cache.account_id == account_id,
                      Cache.is_dir.is_(False), Cache.id.in_(batch)).with_for_update()
        _delete(db, Cache, account_id, [key for key, fid in db.execute(stmt) if cached[key] == fid])


def _remove_slots(db, tid, account_id, ids, unbound, retired):
    removed, unbound_keys, unbound_hashes = {}, set(), set()
    stmt = select(Slot.id, Slot.fid, Slot.full_path, Slot.replica_hash, Slot.season, Slot.episode,
                  Slot.episode_end, Slot.period_raw, Slot.content_variant).where(
        Slot.task_id == tid, Slot.account_id == account_id)
    for row in db.execute(stmt.with_for_update()):
        if not row.fid and row.full_path in unbound:
            unbound_hashes.add(row.replica_hash)
            numbers = set(episode_numbers(row))
            if row.period_raw and row.period_raw.isdecimal():
                numbers.add(int(row.period_raw))
            unbound_keys.update((row.season, ep, row.content_variant) for ep in numbers)
        elif row.fid not in ids:
            continue
        if row.season > 0 and row.content_variant == "main":
            retired.update(ReplicaEvidence((row.season, n), row.replica_hash)
                           for n in episode_numbers(row) if n > 0)
        removed[row.id] = row.full_path
    _delete(db, Slot, account_id, removed)
    return removed, unbound_keys, unbound_hashes


def _remove_legacy(db, tid, account_id, ids, unbound_keys, retired):
    deleted, lost = {}, set()
    stmt = select(Legacy.id, Legacy.fid, Legacy.season, Legacy.episode, Legacy.content_variant).where(
        Legacy.task_id == tid, Legacy.account_id == account_id)
    for key, fid, season, episode, variant in db.execute(stmt.with_for_update()):
        ordinal = season, episode, variant
        if fid in ids or (not fid and ordinal in unbound_keys):
            deleted[key] = fid
            lost.add(ordinal)
            if fid and season > 0 and episode > 0 and variant == "main":
                retired.add(ReplicaEvidence((season, episode), replica_hash(account_id, fid)))
    _delete(db, Legacy, account_id, deleted)
    return deleted, lost


def _resolve(db, state, account_id, ids, removed, deleted, unbound_hashes):
    resolved = 0
    paths = {p for p in removed.values() if p}
    pending = db.scalars(select(Conflict).where(
        Conflict.task_id == state.task_id, Conflict.resolved.is_(False))).all()
    for item in pending:
        # A preserved row ID can now name another file. Never close the old
        # file's ledger merely because its replacement was deleted.
        source = item.v1_row_id
        same_source = source in deleted and (item.fid or None) == (deleted[source] or None)
        if item.account_id != account_id and not (item.account_id is None and same_source):
            continue
        detail = json.loads(item.detail_json)
        matched = same_source or item.fid in ids or detail.get("slot_id") in removed
        if not item.fid and (detail.get("path") or detail.get("full_path")) in paths:
            matched = True
        if source and not item.fid and unbound_hashes:
            # A backfilled null FID has no path until enrichment. Its replica
            # still carries the original source ID even after a v1 overwrite.
            matched |= replica_hash(account_id, None, source_ref=source) in unbound_hashes
        if matched:
            item.resolved = True
            resolved += 1
    db.flush()
    state.conflict_count = len(pending) - resolved
    return resolved


def retire(db, account_id, ids, paths, expected, *, preserve_cache=False):
    from app.services.drama_slot_v2_backfill import finish_task

    paths, expected = list(paths), dict(expected)
    tasks, unbound, cached, snapshots = _discover(db, account_id, ids, paths, expected)
    controls = {tid: guard_writer(db, tid) for tid in tasks}
    states = {tid: lock_state(db, tid) for tid in tasks}
    retired = {tid: set() for tid in tasks}
    slots = {tid: _remove_slots(db, tid, account_id, ids, unbound, retired[tid]) for tid in tasks}
    legacy = shadow = snapshot_count = 0
    for tid, state in states.items():
        removed, unbound_keys, unbound_hashes = slots[tid]
        deleted, lost = _remove_legacy(db, tid, account_id, ids, unbound_keys, retired[tid])
        legacy += len(deleted)
        shadow += len(removed)
        if lost:
            survivors = db.execute(select(Slot.__table__).where(
                Slot.task_id == tid, Slot.verification_state == "verified")).mappings()
            project_legacy(db, survivors, only=lost)
        resolved = _resolve(db, state, account_id, ids, removed, deleted, unbound_hashes)
        count, live, stale = 0, False, False
        if tid in snapshots:
            count, live, stale = _retire_snapshot(db, tid, account_id, ids, paths, expected, retired[tid])
            snapshot_count += count
        if removed or deleted or resolved or count:
            touch(controls[tid])
            finish_task(db, state, retiring=True)
            if retired[tid] and controls[tid]:
                from app.services.drama_progress_marks import record_retirement
                record_retirement(db, tid, retired[tid], not live and state.status == "completed_empty")
            if stale and controls[tid]:
                from app.services.drama_progress_marks import Mark, mark_view, record_progress_mark
                from app.services.drama_slot_cutover_fence import now

                mark = db.get(Mark, tid, with_for_update=True)
                if mark is None:
                    task = db.get(Task, tid)
                    mark = record_progress_mark(db, task, anchor=mark_view(task, None).anchor)
                if not retired[tid]:
                    mark.retire_epoch = max(mark.snapshot_epoch, mark.retire_epoch) + 1
                    mark.updated_at = now()
                mark.evidence_state = "degraded"
    if not preserve_cache:
        _evict_cache(db, account_id, cached)
    db.flush()
    return max(legacy, shadow, snapshot_count)
