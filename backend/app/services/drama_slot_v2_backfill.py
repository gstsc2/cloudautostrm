"""Wave 2 keyset migration. Each data commit precedes its own durable cursor commit."""
from __future__ import annotations

from sqlalchemy import func, select

from app.core.errors import ApiError
from app.models.drama_slot_cutover import DramaSlotCutoverControl as Control
from app.services.drama_slot_cutover_fence import auto_publish_enabled, guard_writer, touch
from app.services.drama_slot_v2_conflicts import migrate_rows
from app.services.drama_slot_v2_discovery import pending_task
from app.services.drama_slot_v2_store import Conflict, Legacy, Slot, State, lock_task, reconcile_task


def next_task(db, after=None):
    if after is None:
        return pending_task(db)
    stmt = (select(Legacy.task_id).outerjoin(State, Legacy.task_id == State.task_id)
            .outerjoin(Control, Legacy.task_id == Control.task_id)
            .where(State.task_id.is_(None), Control.task_id.is_(None)))
    return db.scalar(stmt.where(Legacy.task_id > after).order_by(Legacy.task_id).limit(1))


def _check_auto_publish(db, state):
    """An opt-in at discovery cannot override a later freeze or a failed proof."""
    control = db.get(Control, state.task_id)
    if not control or control.read_route != "v2":
        return
    if auto_publish_enabled(db, state.task_id, control.task_uid):
        from app.services.drama_slot_cutover_fingerprint import snapshot
        from app.services.drama_slot_cutover_validation import validate

        plan = validate(db, snapshot(db, state.task_id, control), control)
        if plan.summary.verified and not plan.missing:
            control.last_verified_digest = plan.summary.digest
            return
    control.read_route, control.phase = "legacy", "idle"
    control.route_epoch += 1


def finish_task(db, state, *, retiring=False):
    tid = state.task_id
    # Control was admitted before State. Flush it before publishing even a
    # shadow READY marker, including when retirement resolves the last conflict.
    if state.status not in ("verified_complete", "completed_empty") and not db.get(Control, tid):
        guard_writer(db, tid, backfill=True)
    db.flush()
    report = reconcile_task(db, tid)
    if retiring and state.status in ("unmigrated", "backfilling") and report["unexplained_diff"]:
        # A deletion between batches must not strand the unprocessed tail.
        return
    state.v1_rows_seen = report["v1_rows_seen"]
    state.v2_rows_written = report["v2_rows_written"]
    state.conflict_count = db.scalar(select(func.count()).select_from(Conflict).where(
        Conflict.task_id == tid, Conflict.resolved.is_(False)))
    if state.status in ("unmigrated", "backfilling"):
        db.flush()
        _check_auto_publish(db, state)
    if state.conflict_count or report["unexplained_diff"] or report["unverified"]:
        state.status = "has_conflict"
    else:
        state.status = "verified_complete" if state.v2_rows_written else "completed_empty"


def backfill_batch(factory, tid, *, batch_size=200, after_data_commit=None):
    if batch_size < 1:
        raise ValueError("batch_size must be positive")
    with factory() as db, db.begin():
        state = lock_task(db, tid, backfill=True)
        if state.status == "completed_empty" and db.scalar(
                select(Legacy.id).where(Legacy.task_id == tid).limit(1)) is not None:
            # A new v1-only write can reuse the last rowid, even for the same task.
            control = db.get(Control, tid)
            if control and control.read_route == "v2":
                control.read_route, control.phase = "legacy", "idle"
                control.route_epoch += 1
            state.status, state.last_cursor_id = "unmigrated", 0
        if state.status not in ("unmigrated", "backfilling"):
            return False
        touch(db.get(Control, tid))
        state.status = "backfilling"
        cursor = state.last_cursor_id
        rows = db.scalars(select(Legacy).where(Legacy.task_id == tid, Legacy.id > cursor)
                          .order_by(Legacy.id).limit(min(batch_size, 400))).all()
        if not rows:
            finish_task(db, state)
            return False
        migrate_rows(db, tid, rows)
        last = rows[-1].id
    if after_data_commit:
        after_data_commit(tid, last)
    with factory() as db, db.begin():
        guard_writer(db, tid, backfill=True)
        state = db.scalar(select(State).where(State.task_id == tid).with_for_update())
        if state and state.status == "backfilling" and state.last_cursor_id == cursor:
            state.last_cursor_id = last
            state.v1_rows_seen += len(rows)
            state.v2_rows_written = db.scalar(select(func.count()).select_from(Slot).where(Slot.task_id == tid))
            state.conflict_count = db.scalar(select(func.count()).select_from(Conflict).where(
                Conflict.task_id == tid, Conflict.resolved.is_(False)))
    return True


def run_backfill(factory, *, batch_size=200, cancelled=None, after_data_commit=None):
    batches = 0
    after = None
    while not cancelled or not cancelled():
        with factory() as db:
            tid = next_task(db, after)
            if tid is None and after is not None:
                tid = next_task(db)
        if tid is None:
            break
        after = tid
        while not cancelled or not cancelled():
            try:
                more = backfill_batch(factory, tid, batch_size=batch_size, after_data_commit=after_data_commit)
            except ApiError as exc:
                if exc.http_status != 423:
                    raise
                break
            if not more:
                break
            batches += 1
    return {"batches": batches}
