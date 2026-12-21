"""Durable task admission. Remote work must run outside these short transactions."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import logging
from secrets import token_hex
from time import monotonic, sleep
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.error_catalog import lookup_error
from app.core.errors import ApiError
from app.models.drama_episode_progress_index import DramaEpisodeProgressIndex as Legacy
from app.models.drama_episode_slot_v2 import DramaEpisodeSlotBackfillState as State
from app.models.drama_slot_cutover import DramaSlotCutoverControl as Control, DramaSlotWriterLease as Lease
from app.models.task import Task
from app.services.drama_migration_flags import get_drama_migration_flags, resolve_task_flag_decision

LEASE_SECONDS = 60
HEARTBEAT_SECONDS = 10


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def expired(until):
    return until is None or until.replace(tzinfo=None) <= now()


def reject(code, status=409):
    entry = lookup_error(code)
    raise ApiError(code, code if entry["unknown"] else entry["message"], http_status=status)


def begin_sqlite(db, *, write):
    connection = db.connection()
    if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE" if write else "BEGIN")


def locked(db, model, key):
    return db.get(model, key, with_for_update=True, populate_existing=True)


def auto_publish_enabled(db, tid, uid):
    with Session(db.connection()) as reader:
        flags = get_drama_migration_flags(reader)
    decision = resolve_task_flag_decision(flags, task_id=tid, task_uid=uid)
    return flags.slot_v2_auto_publish_legacy and decision.cutover_enabled


def _initial_route(db, tid, uid, *, backfill):
    from app.services.drama_slot_v2_store import READY

    row = db.execute(select(State.status, State.schema_version, State.conflict_count)
                     .where(State.task_id == tid)).first()
    has_legacy = db.scalar(select(Legacy.id).where(Legacy.task_id == tid).limit(1)) is not None
    if row and row.status in READY and row.schema_version == 1 and not row.conflict_count:
        if row.status != "completed_empty" or not has_legacy:
            return "v2"
    if not backfill and not has_legacy and (not row or row.status == "unmigrated"):
        return "v2"  # First full live write.
    if backfill and auto_publish_enabled(db, tid, uid):
        return "v2"
    return "legacy"


def _reuse_empty_control(db, control, uid):
    """A new UID may start fresh only after the old task was fully removed."""
    from app.services.drama_slot_v2_store import Conflict, Slot

    tid = control.task_id
    if control.phase not in ("idle", "active") or control.active_op_id or writer_deadlines(db, tid, include_reconcile=True):
        reject("ORPHAN_TASK_ROW")
    for model in (State, Slot, Legacy, Conflict):
        if db.scalar(select(model.task_id).where(model.task_id == tid).limit(1).with_for_update()) is not None:
            reject("ORPHAN_TASK_ROW")
    control.task_uid, control.read_route, control.phase = uid, "v2", "active"
    control.route_epoch = control.data_epoch = control.fence_epoch = 0
    control.last_verified_digest = control.owner_token = control.lease_until = None
    control.updated_at = now()


def lock_control(db, tid, *, backfill=False, fresh_writer=False):
    """Serialize even the first admission. Never upsert a route or a different UID."""
    from app.services.drama_slot_v2_store import insert_once

    begin_sqlite(db, write=True)
    uid = db.scalar(select(Task.task_uid).where(Task.id == tid))
    if not uid:
        if locked(db, Control, tid) is not None:
            reject("ORPHAN_TASK_ROW")
        return None  # Orphan backfill still records its conflict.
    if not db.scalar(select(Control.task_uid).where(Control.task_id == tid)):
        route = _initial_route(db, tid, uid, backfill=backfill)
        insert_once(db, Control, dict(task_id=tid, task_uid=uid, read_route=route,
                    phase="active" if route == "v2" else "idle", route_epoch=0,
                    data_epoch=0, fence_epoch=0, updated_at=now()))
    control = locked(db, Control, tid)
    if fresh_writer and control and control.task_uid != uid:
        _reuse_empty_control(db, control, uid)
    if control is None or control.task_uid != uid:
        reject("ORPHAN_TASK_ROW")
    if control.phase in ("idle", "active"):
        reconcile_expired(db, control)
    return control


def touch(control):
    if control is not None:
        control.data_epoch += 1
        control.updated_at = now()


def _owned(db, control, ticket):
    if not ticket or not control:
        reject("WRITER_LEASE_LOST", 423)
    lease = locked(db, Lease, ticket.lease_id)
    if (not lease or lease.owner_token != ticket.owner_token or lease.task_id != control.task_id
            or lease.task_uid != control.task_uid or lease.fence_epoch != ticket.fence_epoch):
        reject("WRITER_LEASE_LOST", 423)
    return lease


def bind_writer_lease(db, lease):
    """Carry a ticket into the index/history callback session, including during drain."""
    db.info.setdefault("slot_writer_leases", {})[lease.task_id] = lease


def validate_writer_lease(db, lease, *, continuing=False):
    """A rollback waits for an admitted transfer sequence, including its final accounting."""
    from app.models.drama_slot_cutover import DramaSlotCutoverOp as Op

    with Session(db.get_bind()) as tx, tx.begin():
        bind_writer_lease(tx, lease)
        control = guard_writer(tx, lease.task_id)
        if not control or get_drama_migration_flags(tx).drama_high_risk_freeze:
            reject("CUTOVER_LOCKED", 423)
        if control.phase == "draining":
            if continuing and control.active_op_id and tx.scalar(select(Op.op_id).where(
                    Op.op_id == control.active_op_id, Op.task_id == lease.task_id, Op.task_uid == lease.task_uid,
                    Op.action == "rollback", Op.status == "running")):
                return
            reject("CUTOVER_LOCKED", 423)
        if control.fence_epoch != lease.fence_epoch and not continuing:
            reject("CUTOVER_LOCKED", 423)


def guard_writer(db, tid, *, backfill=False):
    control = lock_control(db, tid, backfill=backfill, fresh_writer=not backfill)
    if control is None:
        return None
    ticket = db.info.get("slot_writer_leases", {}).get(tid)
    if control.phase not in ("idle", "active") and not (ticket and control.phase == "draining"):
        reject("CUTOVER_LOCKED", 423)
    if ticket:
        lease = _owned(db, control, ticket)
        # An aborted drain can leave admitted callbacks several epochs behind.
        # Only a still-owned durable ticket may finish that work.
        if expired(lease.lease_until) or lease.fence_epoch > control.fence_epoch - int(control.phase == "draining"):
            reject("WRITER_LEASE_LOST", 423)
    return control


def _destination(account_name, savepath):
    from app.services.task_savepath_snapshot import _normalize_savepath

    pair = [str(account_name or "").strip(), _normalize_savepath(savepath)]
    return sha256(json.dumps(pair).encode()).hexdigest()[:32]


def destination_account(db, account_name, shareurl):
    """Use the same eligible disk as a full snapshot until the adapter is selected."""
    if not str(account_name or "").strip():
        from app.services.drive_browse import resolve_directory_account

        try:
            account_name = resolve_directory_account(db, None, shareurl).name
        except ApiError as exc:
            # Tasks awaiting a link or an available account can still admit local maintenance.
            logging.getLogger(__name__).debug("No directory account at admission (%s)", exc.code)
    return str(account_name or "").strip()


def _task_destination(db, control):
    row = db.execute(select(Task.account_name, Task.savepath, Task.shareurl).where(
        Task.id == control.task_id, Task.task_uid == control.task_uid).with_for_update()).one()
    return _destination(destination_account(db, row.account_name, row.shareurl), row.savepath)


def guard_other_leases(db, tid, ticket=None):
    """Under the control lock, exclude only the validated owner, never pending scans."""
    stmt = select(Lease.lease_id).where(Lease.task_id == tid)
    if ticket:
        stmt = stmt.where(Lease.lease_id != ticket.lease_id)
    if db.scalar(stmt.with_for_update()):
        reject("CUTOVER_LOCKED", 423)


def rebind_destination(db, ticket, task, *, runtime_destination=None):
    """Retarget the durable row and advance its in-memory ticket only on commit."""
    from app.db.session import after_session_commit

    row = _owned(db, guard_writer(db, task.id), ticket)
    destination = runtime_destination or _destination(
        destination_account(db, task.account_name, task.shareurl), task.savepath)
    if row.owner_token[32:] != destination:
        guard_other_leases(db, ticket.task_id, ticket)
        token = row.owner_token[:32] + destination
        row.owner_token = token
        after_session_commit(db, lambda: setattr(ticket, "owner_token", token))


def acquire_writer_lease(db, task_id, writer_kind, *, task_uid=None, ttl=LEASE_SECONDS):
    """Call before remote I/O. Release only after the durable callback has finished."""
    if not writer_kind or writer_kind == "reconcile" or len(writer_kind) > 32 or ttl <= 0:
        raise ValueError("Invalid writer lease")
    with Session(db.get_bind(), expire_on_commit=False) as tx, tx.begin():
        control = guard_writer(tx, task_id)
        if not control or (task_uid is not None and control.task_uid != task_uid):
            reject("ORPHAN_TASK_ROW")
        flags = get_drama_migration_flags(tx)
        if flags.drama_high_risk_freeze:
            reject("CUTOVER_LOCKED", 423)
        stamp = now()
        # The existing 64-character field holds a random nonce and a durable destination fingerprint.
        token = token_hex(16) + _task_destination(tx, control)
        lease = Lease(lease_id=str(uuid4()), task_id=task_id, task_uid=control.task_uid,
                      fence_epoch=control.fence_epoch, owner_token=token, writer_kind=writer_kind,
                      heartbeat_at=stamp, lease_until=stamp + timedelta(seconds=ttl))
        tx.add(lease)
    bind_writer_lease(db, lease)
    return lease


def heartbeat_writer_lease(db, lease, *, ttl=LEASE_SECONDS):
    if ttl <= 0:
        raise ValueError("Invalid writer lease duration")
    with Session(db.get_bind()) as tx, tx.begin():
        bind_writer_lease(tx, lease)
        guard_writer(tx, lease.task_id)
        row = locked(tx, Lease, lease.lease_id)
        row.heartbeat_at = now()
        row.lease_until = row.heartbeat_at + timedelta(seconds=ttl)
        return row.lease_until


def release_writer_lease(db, lease):
    with Session(db.get_bind()) as tx, tx.begin():
        control = lock_control(tx, lease.task_id)
        row = _owned(tx, control, lease)
        if not expired(row.lease_until):
            tx.delete(row)
    db.info.get("slot_writer_leases", {}).pop(lease.task_id, None)


def check_owner(control, op_id, owner, phase):
    if (not control or control.active_op_id != op_id or control.owner_token != owner
            or control.phase != phase or expired(control.lease_until)):
        reject("CUTOVER_OWNERSHIP_LOST", 423)


def reconcile_expired(db, control, *, scan_started_at=None, scanned_destination=None):
    """Fence dead owners. Retain an outcome receipt until a subsequent full drive read."""
    if control.phase not in ("idle", "active"):
        return 0
    stmt = select(Lease).where(Lease.task_id == control.task_id, Lease.task_uid == control.task_uid,
                               Lease.lease_until <= now())
    if scan_started_at is None:
        stmt = stmt.where(Lease.writer_kind != "reconcile")
    rows = db.scalars(stmt.with_for_update().execution_options(populate_existing=True)).all()
    destination = None
    if scan_started_at and rows:
        if scanned_destination is not None:
            destination = _destination(*scanned_destination)
        else:
            # Compatibility with legacy scans for tasks without a named account.
            account, path = db.execute(select(Task.account_name, Task.savepath).where(
                Task.id == control.task_id, Task.task_uid == control.task_uid)).one()
            if not account:
                destination = _destination(account, path)
    changed = 0
    for row in rows:
        if (scan_started_at and row.lease_until.replace(tzinfo=None) <= scan_started_at
                and row.owner_token[32:] == destination):
            db.delete(row)
        elif row.writer_kind != "reconcile":
            row.owner_token = token_hex(16) + row.owner_token[32:]
            row.writer_kind = "reconcile"
        else:
            continue
        changed += 1
    if changed:
        touch(control)
        db.flush()
    return changed


def writer_deadlines(db, tid, *, include_reconcile=False):
    control = db.get(Control, tid)
    if control:
        reconcile_expired(db, control)
    stmt = select(Lease.lease_until).where(Lease.task_id == tid)
    # Ordinary edits can proceed while a scan is pending. Route transitions cannot.
    if not include_reconcile and control and control.phase in ("idle", "active"):
        stmt = stmt.where(Lease.writer_kind != "reconcile")
    return db.scalars(stmt.with_for_update()).all()


def drain_writers(db, task_id, op_id, owner_token, *, timeout=30):
    deadline = monotonic() + timeout
    while True:
        with Session(db.get_bind()) as tx, tx.begin():
            control = lock_control(tx, task_id)
            check_owner(control, op_id, owner_token, "draining")
            leases = writer_deadlines(tx, task_id, include_reconcile=True)
            if any(map(expired, leases)):
                # A known pending scan must prevent cutover without permanently blocking
                # the very snapshot writer that can settle it. No route has changed yet.
                from app.models.drama_slot_cutover import DramaSlotCutoverOp as Op
                from app.services.drama_slot_cutover_recovery import release_fence

                unresolved = tx.scalar(select(Lease.lease_id).where(
                    Lease.task_id == task_id, Lease.lease_until <= now(), Lease.writer_kind != "reconcile"))
                op = locked(tx, Op, op_id)
                if unresolved or not op or op.status != "running" or op.task_uid != control.task_uid:
                    reject("WRITER_OUTCOME_UNKNOWN", 423)
                op.status, op.finished_at = "rejected", now()
                op.result_json = '{"reason":"WRITER_OUTCOME_UNKNOWN"}'
                release_fence(control, "active" if control.read_route == "v2" else "idle")
                break
            if not leases:
                control.phase = "frozen"
                control.updated_at = now()
                return
        if monotonic() >= deadline:
            reject("WRITER_DRAIN_TIMEOUT", 423)
        sleep(0.05)
    reject("WRITER_OUTCOME_UNKNOWN", 423)
