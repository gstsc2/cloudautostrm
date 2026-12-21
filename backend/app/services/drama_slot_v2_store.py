"""Transactional episode projections. The caller owns commit and rollback."""
from __future__ import annotations

from collections.abc import Mapping
import logging

from sqlalchemy import delete, func, null, select, union_all
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.dialects import mysql, sqlite

from app.models.drama_episode_progress_index import DramaEpisodeProgressIndex as Legacy
from app.models.drama_episode_slot_v2 import (
    DramaEpisodeProgressIndexV2 as Slot, DramaEpisodeSlotBackfillState as State, DramaEpisodeSlotConflict as Conflict,
)
from app.models.drama_slot_cutover import DramaSlotCutoverControl as Control
from app.models.task import Task
from app.services.canonical_episode_slot import CanonicalEpisodeSlot, anchored, episode_numbers, replica_hash
from app.services.drama_migration_contracts import CutoverVerificationSummary, SlotReadView
from app.services.drama_migration_flags import get_drama_migration_flags, resolve_task_flag_decision
from app.services.drama_slot_cutover_fence import guard_writer, touch
from app.services.drama_slot_v2_entries import SlotBuilder, task_identity
from app.services.drama_slot_v2_projection import project_legacy

logger = logging.getLogger(__name__)
READY = ("verified_complete", "completed_empty")


def insert_for(db, model):
    dialect = mysql if db.get_bind().dialect.name in ("mysql", "mariadb") else sqlite
    return dialect.insert(model.__table__)


def insert_once(db, model, values):
    stmt = insert_for(db, model).values(values)
    if hasattr(stmt, "excluded"):
        stmt = stmt.on_conflict_do_nothing()
    else:
        stmt = stmt.on_duplicate_key_update(task_id=stmt.inserted.task_id)
    db.execute(stmt)


def lock_task(db, tid, *, backfill=False):
    control = guard_writer(db, tid, backfill=backfill)
    if not backfill:
        touch(control)
    return lock_state(db, tid)


def lock_state(db, tid):
    """Caller already holds Control, in ascending order for multi-task writers."""
    insert_once(db, State, {"task_id": tid})
    return db.scalar(select(State).where(State.task_id == tid).with_for_update()
                     .execution_options(populate_existing=True))


def write_slots(db, rows, *, backfill=False):
    for start in range(0, len(rows), 40):
        batch = rows[start:start + 40]
        if backfill:
            insert_once(db, Slot, batch)  # A replay must never overwrite a newer transfer.
            continue
        stmt = insert_for(db, Slot).values(batch)
        incoming = stmt.excluded if hasattr(stmt, "excluded") else stmt.inserted
        values = {key: incoming[key] for key in batch[0]}
        if hasattr(stmt, "excluded"):
            stmt = stmt.on_conflict_do_update(index_elements=["task_id", "slot_hash", "replica_hash"], set_=values)
        else:
            stmt = stmt.on_duplicate_key_update(**values)
        db.execute(stmt)


def reconcile_task(db, tid):
    """Explain losses against the ledger, and distinguish v2 replicas from unexpected extra slots."""
    blocked = set(db.scalars(select(Conflict.v1_row_id).where(
        Conflict.task_id == tid, Conflict.v1_row_id.is_not(None), Conflict.resolved.is_(False))))
    legacy = db.execute(select(Legacy.id, Legacy.season, Legacy.episode, Legacy.content_variant,
                               Legacy.account_id, Legacy.fid, Legacy.quality_rank, Legacy.file_size)
                        .where(Legacy.task_id == tid))
    task = task_identity(db, tid)
    expected, projected = set(), set()
    seen = 0
    for row in legacy:
        seen += 1
        projected.add((row.season, row.episode, row.content_variant))
        if row.id not in blocked:
            expected.add(tuple(row)[1:])
    actual, extra = set(), set()
    written = invalid = 0
    for slot in db.scalars(select(Slot).where(Slot.task_id == tid)
                           .execution_options(yield_per=200, populate_existing=True)):
        written += 1
        if not task or not valid_slot(task, slot):
            invalid += 1
            continue
        # A v1 source may only retain the first episode of a pack, or the original date token.
        numbers = set(episode_numbers(slot))
        if slot.period_raw and slot.period_raw.isdigit():
            numbers.add(int(slot.period_raw))
        keys = {(slot.season, ep, slot.content_variant) for ep in numbers}
        if not keys.intersection(projected):
            extra.add(slot.slot_hash)
        actual.update((*key, slot.account_id, slot.fid, slot.quality_rank, slot.file_size) for key in keys)
    return dict(v1_rows_seen=seen, v2_rows_written=written, explained_conflicts=len(blocked),
                unverified=invalid, unexplained_diff=len(expected - actual) + len(extra))


def _clear_shadow(db, tid):
    for model in (Slot, Conflict):
        db.execute(delete(model).where(model.task_id == tid))


def reset_task(db, tid):
    state = lock_task(db, tid)
    _clear_shadow(db, tid)
    result = db.execute(delete(Legacy).where(Legacy.task_id == tid))
    db.delete(state)
    db.flush()
    return int(result.rowcount or 0)


def dual_write(db, tid, account_id, entries, replace_task):
    from app.services.drama_slot_v2_conflicts import guard_shared_fids, record_live_conflicts

    state = lock_task(db, tid)
    if replace_task:
        _clear_shadow(db, tid)
        state.status, state.last_cursor_id, state.schema_version = "unmigrated", 0, 1
        state.v1_rows_seen = state.v2_rows_written = state.conflict_count = 0
    task = task_identity(db, tid)
    if task is None:
        # Leave orphan sources visible for the Wave 2 ledger, never invent a work identity.
        from app.services.drama_progress_index import normalize_content_variant
        if replace_task:
            db.execute(delete(Legacy).where(Legacy.task_id == tid))
            db.flush()
        return project_legacy(db, [dict(task_id=tid, account_id=account_id, season=r.get("season", 1),
            episode=r["episode"], content_variant=normalize_content_variant(r.get("content_variant")),
            quality_rank=r.get("quality_rank", 1), file_size=r.get("file_size"), fid=r.get("fid"),
            updated_at=func.now()) for r in entries if r.get("episode")])
    builder = SlotBuilder(db, task)
    replicas = {}
    for raw in entries:
        if isinstance(raw, Mapping):
            try:
                row = builder.build(raw, account_id)
                replicas[row["slot_hash"], row["replica_hash"]] = row
            except (ValueError, TypeError) as exc:
                logger.warning("Invalid progress entry task=%s (%s)", tid, type(exc).__name__)
    rows = list(replicas.values())
    fresh = replace_task or (state.status == "unmigrated" and not db.scalar(
        select(Legacy.id).where(Legacy.task_id == tid).limit(1)))
    pending = not fresh and state.status in ("unmigrated", "backfilling")
    changed = guard_shared_fids(db, tid, account_id, rows, pending=pending)
    write_slots(db, rows)
    if replace_task:
        db.execute(delete(Legacy).where(Legacy.task_id == tid))
    count = project_legacy(db, rows, preserve=pending)
    if any(r["verification_state"] != "verified" for r in rows):
        record_live_conflicts(db, state, changed)
        if not pending:
            state.status = "has_conflict"
    elif (fresh or state.status in READY) and (rows or replace_task):
        state.status = "verified_complete" if rows else "completed_empty"
    db.flush()
    return count


def valid_slot(task, row):
    if (row.verification_state != "verified" or row.slot_schema_version != 1
            or not anchored(row.account_id, row.fid) or row.fid != row.fid.strip()
            or row.replica_hash != replica_hash(row.account_id, row.fid)
            or row.season < 0 or not row.episode or row.episode < 1 or not episode_numbers(row)):
        return False
    slot = CanonicalEpisodeSlot.from_entry(task, vars(row))
    return (slot.slot_hash == row.slot_hash and slot.work_key == row.work_key
            and all(getattr(row, k) == getattr(slot, k) for k in ("edition", "part", "hdr_bucket", "content_variant")))


def legacy_covers(legacy, slots):
    keys = {(r.season, r.episode, r.content_variant) for r in legacy}
    return all((s.season, ep, s.content_variant) in keys for s in slots for ep in episode_numbers(s))


def _read_view(task, control, state, conflict, slots, legacy, flags, verify_op=None):
    tid = task.id
    if control and control.task_uid != task.task_uid:
        return SlotReadView(tid, "legacy_protected", 0)
    epoch = control.route_epoch if control else 0
    gate = resolve_task_flag_decision(flags, task_id=tid, task_uid=task.task_uid)
    forced = gate.reason in ("slot_v2_force_legacy_read", "task_denylist") or flags.slot_v2_force_legacy_read
    ready = (state and state.status in READY and state.schema_version == 1
             and not state.conflict_count and not conflict)
    desired = control.read_route == "v2" if control else bool(ready)
    verifying = control and control.phase == "verifying" and verify_op and control.active_op_id == verify_op
    protected = bool(control and (control.phase == "blocked" or control.read_route not in ("legacy", "v2")
                                 or (desired and control.phase != "active" and not verifying)))
    if ready and state.status == "completed_empty" and not slots and not legacy:
        route = "legacy_protected" if protected else "v2" if desired and not forced else "legacy"
        return SlotReadView(tid, route, epoch, (), CutoverVerificationSummary(verified=True),
                            evidence_state="completed_empty")
    verified = bool(ready and state.status == "verified_complete" and slots
                    and all(valid_slot(task, s) for s in slots))
    if desired and verified and not forced and not protected:
        from app.services.canonical_episode_slot import slot_counts
        counts = slot_counts(slots)
        return SlotReadView(tid, "v2", epoch, tuple(slots),
                            CutoverVerificationSummary(verified=True, v1_rows_seen=len(legacy),
                                                       v2_rows_written=len(slots),
                                                       physical_files=counts["physical_files"],
                                                       logical_slots=counts["logical_versions"],
                                                       covered_pairs=counts["verified_coverage"]),
                            evidence_state="verified_complete")
    if desired and not verified:
        protected = True
    if verified and (desired or epoch) and not legacy_covers(legacy, slots):
        return SlotReadView(tid, "legacy_protected", epoch, tuple(slots), evidence_state="partial")
    problem = conflict or (state and (state.status == "has_conflict" or state.conflict_count))
    evidence = "conflict" if problem else "partial" if legacy else "unknown"
    return SlotReadView(tid, "legacy_protected" if protected else "legacy", epoch,
                        tuple(legacy) if legacy else None, evidence_state=evidence)


def _read_batch(db, ids, flags):
    # Union the row pointers rather than multiplying v1 by v2. The two
    # projections, UID, gate and unresolved ledger share one statement snapshot.
    pointers = union_all(
        select(Slot.task_id, Slot.id.label("sid"), null().label("lid")).where(Slot.task_id.in_(ids)),
        select(Legacy.task_id, null(), Legacy.id).where(Legacy.task_id.in_(ids)),
    ).subquery()
    conflict = select(Conflict.id).where(Conflict.task_id == Task.id, Conflict.resolved.is_(False)).exists()
    stmt = (select(Task.id, Task.task_uid, Task.tmdb_id, Task.tmdb_media_type,
                   Task.episode_order_mode, Task.tmdb_episode_group_id, Control, State, conflict, Slot, Legacy)
            .select_from(Task).outerjoin(Control, Control.task_id == Task.id)
            .outerjoin(State, State.task_id == Task.id).outerjoin(pointers, pointers.c.task_id == Task.id)
            .outerjoin(Slot, Slot.id == pointers.c.sid).outerjoin(Legacy, Legacy.id == pointers.c.lid)
            .where(Task.id.in_(ids)).execution_options(populate_existing=True))
    groups = {}
    for row in db.execute(stmt):
        task, slots, legacy = groups.setdefault(row.id, (row, [], []))
        if row[-2] is not None:
            slots.append(row[-2])
        if row[-1] is not None:
            legacy.append(row[-1])
    return {tid: _read_view(row, row[6], row[7], row[8], slots, legacy, flags, db.info.get("verify_slot_op"))
            for tid, (row, slots, legacy) in groups.items()}


def resolve_slot_read_view(db, task_ids) -> dict[int, SlotReadView]:
    ids = list(dict.fromkeys(tid for tid in task_ids if tid > 0))
    result = {tid: SlotReadView(tid, "legacy_protected", 0) for tid in ids}
    if not ids:
        return result
    flags = get_drama_migration_flags(db)
    with db.no_autoflush:
        for offset in range(0, len(ids), 300):
            try:
                result.update(_read_batch(db, ids[offset:offset + 300], flags))
            except (SQLAlchemyError, ValueError, TypeError) as exc:
                logger.warning("Slot coverage unknown (%s)", type(exc).__name__)
    return result


def query_slots(db, task_ids):
    """Absent means no v2 decision. Only confirmed retirement yields an empty list."""
    return {tid: list(view.rows) for tid, view in resolve_slot_read_view(db, task_ids).items()
            if view.rows is not None and (view.route == "v2" or view.evidence_state == "completed_empty")}
