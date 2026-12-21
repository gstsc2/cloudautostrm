"""Recover interrupted owners without guessing the outcome of external writes."""
from __future__ import annotations

import json

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.drama_slot_cutover import DramaSlotCutoverControl as Control, DramaSlotCutoverOp as Op
from app.models.task import Task
from app.services.drama_slot_cutover_fence import Lease, begin_sqlite, expired, locked, now, reconcile_expired, writer_deadlines

TRANSIENT = ("draining", "frozen", "verifying")


def release_fence(control, phase):
    control.phase = phase
    control.owner_token = control.active_op_id = control.lease_until = None
    control.updated_at = now()


def _abort(tx, control, *, reason, owner=None):
    if not control or control.phase not in TRANSIENT:
        return "skipped"
    if owner is not None and owner != control.owner_token:
        return "skipped"
    op = locked(tx, Op, control.active_op_id) if control.active_op_id else None
    uid = tx.scalar(select(Task.task_uid).where(Task.id == control.task_id).with_for_update())
    verifying = control.phase == "verifying"
    rollback = op and op.action == "rollback"
    if (not op or op.status != ("verifying" if verifying else "running")
            or op.task_id != control.task_id or op.task_uid != uid or control.task_uid != uid
            or op.action not in ("activate", "rollback") or (verifying and rollback)
            or control.read_route != ("v2" if verifying or rollback else "legacy")
            or op.from_epoch + int(verifying) != control.route_epoch):
        control.phase, control.updated_at = "blocked", now()
        return "blocked"
    if owner is None and not expired(control.lease_until):
        return "pending"  # Another process may still own this operation.
    writers = writer_deadlines(tx, control.task_id)
    unknown = any(map(expired, writers)) or reason == "WRITER_OUTCOME_UNKNOWN"
    if writers and not unknown and owner is None:
        return "pending"
    if verifying:
        control.read_route = "legacy"
        control.route_epoch += 1
        unknown = True
    op.status = "aborted" if owner is None or unknown else "rejected"
    op.result_json = json.dumps({"reason": reason})
    op.finished_at = now()
    release_fence(control, "blocked" if unknown else "active" if rollback else "idle")
    return "blocked" if unknown else "aborted"


def abort_owned(db, task_id, owner, reason):
    with Session(db.get_bind()) as tx, tx.begin():
        begin_sqlite(tx, write=True)
        return _abort(tx, locked(tx, Control, task_id), reason=reason, owner=owner)


def _pending():
    stale = select(Lease.task_id).where(Lease.lease_until <= now(), Lease.writer_kind != "reconcile")
    return select(Control.task_id).where(Control.phase.in_(TRANSIENT) | (
        Control.phase.in_(("idle", "active")) & Control.task_id.in_(stale)))


def pending_recovery(db):
    return db.scalar(_pending().limit(1)) is not None


def recover_slot_cutovers(factory):
    """Scan transient controls and expired ordinary writers. Recheck each owner under a fresh lock."""
    with factory() as db:
        ids = db.scalars(_pending()
                         .order_by(Control.task_id)).all()
    counts = dict(aborted=0, blocked=0, pending=0, skipped=0)
    for tid in ids:
        with factory() as tx, tx.begin():
            begin_sqlite(tx, write=True)
            control = locked(tx, Control, tid)
            if control and control.phase in ("idle", "active"):
                counts["reconciled"] = counts.get("reconciled", 0) + reconcile_expired(tx, control)
            else:
                counts[_abort(tx, control, reason="CUTOVER_INTERRUPTED")] += 1
    return counts
