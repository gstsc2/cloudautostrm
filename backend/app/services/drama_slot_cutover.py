"""Single-task slot cutover. Public mutation calls require committed inputs.

Each phase owns its session. Never commit a caller's unrelated changes or hold
a transaction while draining remote writers or waiting for an operation replay.
"""
from __future__ import annotations

from datetime import timedelta
import json
import logging
from secrets import token_hex
from time import monotonic, sleep
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.pool import SingletonThreadPool, StaticPool

from app.core.errors import ApiError
from app.models.drama_slot_cutover import DramaSlotCutoverOp as Op
from app.models.system_config import SystemConfig
from app.schemas.drama_slot_cutover import (
    SlotCutoverConfirmIn, SlotCutoverConfirmOut, SlotCutoverPreviewOut, SlotCutoverRollbackIn,
    SlotCutoverRollbackOut, SlotCutoverStatusOut,
)
from app.services.canonical_episode_slot import verified_pairs
from app.services.drama_migration_flags import (
    DRAMA_MIGRATION_CONFIG_KEY, get_drama_migration_flags, resolve_task_flag_decision,
)
from app.services.drama_slot_cutover_fence import (
    Control, begin_sqlite, check_owner, drain_writers, lock_control, locked, now, reject, touch, writer_deadlines,
)
from app.services.drama_slot_cutover_fingerprint import (
    binding_version, digest, read_task, semantic_digest, sign_preview, snapshot, verify_token,
)
from app.services.drama_slot_cutover_recovery import abort_owned, release_fence
from app.services.drama_slot_cutover_validation import reconcile_published, validate
from app.services.drama_slot_v2_store import Legacy, Slot, State, legacy_covers, resolve_slot_read_view

logger = logging.getLogger(__name__)
PUBLISH_SECONDS = 5
OWNER_SECONDS = 60


def _enabled(db, tid, uid, *, publish=False):
    # Use a transaction-local flag read: never consume the engine TTL at publish.
    with Session(db.connection()) as reader:
        if publish:
            # Pin the current config row, even under MySQL repeatable read.
            current = reader.scalar(select(SystemConfig).where(
                SystemConfig.config_key == DRAMA_MIGRATION_CONFIG_KEY).with_for_update())
            if current is None:
                return False
        flags = get_drama_migration_flags(reader)
    return resolve_task_flag_decision(flags, task_id=tid, task_uid=uid).cutover_enabled


def _status(db, tid, control, task):
    view = resolve_slot_read_view(db, [tid])[tid]
    if control and control.task_uid != task.task_uid:
        control = None
    return dict(task_id=tid, task_uid=task.task_uid, read_route=view.route,
                phase=control.phase if control else "active" if view.route == "v2" else "idle",
                binding_version=binding_version(task) or 0, route_epoch=view.route_epoch,
                data_epoch=control.data_epoch if control else 0, fence_epoch=control.fence_epoch if control else 0,
                active_op_id=control.active_op_id if control else None, verification=view.verification)


def get_slot_cutover_status(db, task_id):
    with db.no_autoflush:
        return SlotCutoverStatusOut(**_status(db, task_id, db.get(Control, task_id, populate_existing=True),
                                               read_task(db, task_id)))


def preview_slot_cutover(db, task_id):
    """No autoflush, DML, journal creation or remote lookups, even on a cache miss."""
    bind = db.get_bind()
    if db.in_transaction() and isinstance(getattr(bind, "pool", None), (StaticPool, SingletonThreadPool)):
        # Join an existing in-memory connection without rolling back its owner.
        bind = db.connection()
    with Session(bind, autoflush=False) as reader:
        begin_sqlite(reader, write=False)
        control = reader.get(Control, task_id)
        snap = snapshot(reader, task_id, control)
        plan = validate(reader, snap, control)
        status = _status(reader, task_id, control, snap.task)
        status["verification"] = plan.summary
        allowed = (plan.summary.verified and status["phase"] == "idle" and status["read_route"] == "legacy"
                   and _enabled(reader, task_id, snap.task.task_uid))
        token = expires = None
        if allowed:
            token, expires = sign_preview(task_id, snap.task.task_uid, snap.binding, status["route_epoch"],
                                          plan.preview_digest)
        return SlotCutoverPreviewOut(**status, can_confirm=allowed, preview_digest=plan.preview_digest,
                                      preview_token=token, expires_at=expires)


def _request(model, request, kwargs):
    if request is not None and kwargs:
        raise ValueError("Provide exactly one request")
    return model.model_validate(request if request is not None else kwargs)


def _result(op):
    if op.status == "committed":
        model = SlotCutoverConfirmOut if op.action == "activate" else SlotCutoverRollbackOut
        return model.model_validate_json(op.result_json)
    if op.status not in ("running", "verifying"):
        reject(json.loads(op.result_json).get("reason", "CUTOVER_INTERRUPTED"))
    return None


def _wait_result(db, op_id):
    deadline = monotonic() + OWNER_SECONDS
    while monotonic() < deadline:
        with Session(db.get_bind()) as reader:
            result = _result(reader.get(Op, op_id))
            if result is not None:
                return result
        sleep(0.05)
    reject("CUTOVER_LOCKED", 423)


def _finish(control, op, *, protected=False, result=None):
    if result is None:
        control.read_route = "legacy"
        control.route_epoch += 1
        result = SlotCutoverRollbackOut(
            task_id=op.task_id, task_uid=op.task_uid, op_id=op.op_id, status="committed",
            route_epoch=control.route_epoch, read_route="legacy_protected" if protected else "legacy")
    release_fence(control, "blocked" if protected else "active" if op.action == "activate" else "idle")
    op.status, op.finished_at = "committed", now()
    op.to_epoch, op.result_json = control.route_epoch, result.model_dump_json()
    return result


def _claim(db, tid, req, action):
    key = digest(req.idempotency_key)
    request_hash = digest([tid, action, req.model_dump()])
    with Session(db.get_bind(), expire_on_commit=False) as tx, tx.begin():
        control = lock_control(tx, tid)
        if not control or req.task_uid != control.task_uid:
            reject("ORPHAN_TASK_ROW")
        prior = tx.scalar(select(Op).where(Op.task_uid == req.task_uid, Op.idempotency_hash == key)
                          .with_for_update())
        if prior:
            if prior.request_hash != request_hash or prior.task_uid != req.task_uid:
                reject("IDEMPOTENCY_CONFLICT")
            return prior, None
        if control.phase not in ("idle", "active"):
            reject("CUTOVER_LOCKED", 423)
        if control.route_epoch != req.expected_route_epoch:
            reject("PREVIEW_STALE")
        task = read_task(tx, tid, lock=True)
        if task.task_uid != req.task_uid:
            reject("ORPHAN_TASK_ROW")
        version = binding_version(task)
        fingerprint = None
        if action == "activate":
            fingerprint = verify_token(tid, req)
            if control.read_route != "legacy" or version != req.expected_binding_version:
                reject("PREVIEW_STALE")
            if not _enabled(tx, tid, req.task_uid):
                reject("CUTOVER_DISABLED", 423)
        elif control.read_route != "v2":
            reject("PREVIEW_STALE")
        op = Op(op_id=str(uuid4()), task_id=tid, task_uid=req.task_uid, action=action,
                idempotency_hash=key, request_hash=request_hash, preview_digest=fingerprint or "",
                binding_version=version or 0, from_epoch=control.route_epoch, to_epoch=control.route_epoch,
                status="running", created_at=now(), result_json="{}")
        tx.add(op)
        owner = token_hex(32)
        control.phase, control.active_op_id, control.owner_token = "draining", op.op_id, owner
        control.fence_epoch += 1
        control.updated_at, control.lease_until = now(), now() + timedelta(seconds=OWNER_SECONDS)
        return op, owner


def _recheck(tx, control, op, req, *, lock):
    snap = snapshot(tx, op.task_id, control, lock=lock)
    plan = validate(tx, snap, control)
    if (control.route_epoch != op.from_epoch or control.read_route != "legacy"
            or snap.task.task_uid != req.task_uid or snap.binding != req.expected_binding_version
            or plan.preview_digest != op.preview_digest or verify_token(op.task_id, req) != op.preview_digest):
        reject("PREVIEW_STALE")
    if not plan.summary.verified:
        reject(plan.summary.blockers[0])
    return snap, plan


def _publish(db, op, req, owner):
    tid = op.task_id
    with Session(db.get_bind()) as reader:
        begin_sqlite(reader, write=False)
        control = reader.get(Control, tid)
        check_owner(control, op.op_id, owner, "frozen")
        _recheck(reader, control, op, req, lock=False)
    start = monotonic()
    with Session(db.get_bind()) as tx, tx.begin():
        control = lock_control(tx, tid)
        check_owner(control, op.op_id, owner, "frozen")
        current = locked(tx, Op, op.op_id)
        if not current or current.status != "running" or writer_deadlines(tx, tid):
            reject("CUTOVER_LOCKED", 423)
        control.phase = "verifying"
        tx.flush()
        snap, plan = _recheck(tx, control, current, req, lock=True)
        state = tx.get(State, tid)
        if not state:
            state = State(task_id=tid)
            tx.add(state)
            tx.flush()
        if plan.missing:
            tx.execute(Slot.__table__.insert(), plan.missing)
            touch(control)
        reconcile_published(tx, snap, plan)
        state.status, state.schema_version, state.conflict_count = "verified_complete", 1, 0
        state.v1_rows_seen, state.v2_rows_written = len(snap.legacy), len(plan.target)
        state.last_cursor_id = max(r.id for r in snap.legacy)
        control.last_verified_digest = plan.summary.digest
        check_owner(control, op.op_id, owner, "verifying")
        if not _enabled(tx, tid, req.task_uid, publish=True):
            reject("CUTOVER_DISABLED", 423)
        control.read_route = "v2"
        control.route_epoch += 1
        current.status, current.to_epoch = "verifying", control.route_epoch
        result = SlotCutoverConfirmOut(task_id=tid, task_uid=op.task_uid, op_id=op.op_id,
                                        route_epoch=control.route_epoch, read_route="v2",
                                        status="committed", verification=plan.summary)
        tx.flush()
        reconcile_published(tx, snap, plan)
        if monotonic() - start >= PUBLISH_SECONDS:
            reject("CUTOVER_BUDGET_EXCEEDED")
        return result, control.data_epoch


def _check_published_view(db, result, data_epoch):
    tid = result.task_id
    with Session(db.get_bind()) as reader:
        begin_sqlite(reader, write=False)
        reader.info["verify_slot_op"] = result.op_id
        control = reader.get(Control, tid)
        view = resolve_slot_read_view(reader, [tid])[tid]
        if (control and control.data_epoch == data_epoch and control.route_epoch == result.route_epoch
                and view.route == "v2" and view.rows is not None
                and semantic_digest(view.rows) == result.verification.digest
                and len(verified_pairs(view.rows)) == result.verification.covered_pairs):
            return
    reject("CUTOVER_VERIFY_FAILED")


def _verify_route(db, result, data_epoch, owner):
    try:
        _check_published_view(db, result, data_epoch)
    except Exception as exc:
        logger.warning("Slot readback failed task=%s (%s)", result.task_id, type(exc).__name__)
        reject("CUTOVER_VERIFY_FAILED")
    with Session(db.get_bind()) as tx, tx.begin():
        control = lock_control(tx, result.task_id)
        check_owner(control, result.op_id, owner, "verifying")
        op = locked(tx, Op, result.op_id)
        if (op.status != "verifying" or control.route_epoch != result.route_epoch
                or control.data_epoch != data_epoch or control.read_route != "v2"
                or not _enabled(tx, result.task_id, result.task_uid, publish=True)):
            reject("CUTOVER_VERIFY_FAILED")
        return _finish(control, op, result=result)


def confirm_slot_cutover(db, task_id, request=None, **kwargs):
    req = _request(SlotCutoverConfirmIn, request, kwargs)
    op, owner = _claim(db, task_id, req, "activate")
    if owner is None:
        return _result(op) or _wait_result(db, op.op_id)
    try:
        drain_writers(db, task_id, op.op_id, owner)
        result, data_epoch = _publish(db, op, req, owner)
        return _verify_route(db, result, data_epoch, owner)
    except Exception as exc:
        reason = exc.code if isinstance(exc, ApiError) else "CUTOVER_FAILED"
        if isinstance(exc, OperationalError):
            reason = "CUTOVER_BUDGET_EXCEEDED"
        abort_owned(db, task_id, owner, reason)
        if isinstance(exc, OperationalError):
            reject(reason)
        raise


def rollback_slot_cutover(db, task_id, request=None, **kwargs):
    req = _request(SlotCutoverRollbackIn, request, kwargs)
    op, owner = _claim(db, task_id, req, "rollback")
    if owner is None:
        return _result(op) or _wait_result(db, op.op_id)
    try:
        drain_writers(db, task_id, op.op_id, owner)
        with Session(db.get_bind()) as tx, tx.begin():
            control = lock_control(tx, task_id)
            check_owner(control, op.op_id, owner, "frozen")
            current = locked(tx, Op, op.op_id)
            if current.status != "running" or writer_deadlines(tx, task_id):
                reject("CUTOVER_LOCKED", 423)
            slots = tx.execute(select(Slot.season, Slot.episode, Slot.episode_end, Slot.content_variant)
                               .where(Slot.task_id == task_id).with_for_update()).all()
            legacy = tx.execute(select(Legacy.season, Legacy.episode, Legacy.content_variant)
                                .where(Legacy.task_id == task_id).with_for_update()).all()
            return _finish(control, current, protected=not legacy_covers(legacy, slots))
    except Exception as exc:
        abort_owned(db, task_id, owner, exc.code if isinstance(exc, ApiError) else "CUTOVER_FAILED")
        raise
