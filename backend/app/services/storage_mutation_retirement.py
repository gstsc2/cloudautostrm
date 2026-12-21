"""Bridge verified native transfers to the existing protected recycle operation."""

import logging
import posixpath

from sqlalchemy import select, update

from app.models.storage_mutation_envelope import StorageMutationEnvelope as Envelope
from app.services import storage_mutation_target as target
from app.services.storage_mutation_envelope import IN_FLIGHT

logger = logging.getLogger(__name__)


def _confirm_file(adapter, item):
    from app.services.library_migrate import _list_entries

    directory, name = posixpath.split(item["path"])
    matches = [f for f in _list_entries(adapter, directory) if f["name"] == name]
    if len(matches) != 1 or matches[0]["is_dir"] or not item.get("fid") or matches[0]["fid"] != item["fid"]:
        raise target.Blocked("provider_identity_changed")
    if not item.get("size") or item["size"] <= 0 or matches[0]["size"] != item["size"]:
        raise target.Blocked("provider_size_changed")


def begin_recycle(db, aid, targets):
    """Arm the durable fence under the account lock, just before the first source mutation."""
    key = db.info.get("retiring_operation")
    if not key:
        return
    op_id, path, fid = key
    if len(targets) != 1 or (targets[0]["path"], targets[0]["fid"]) != (path, fid):
        raise target.Blocked("unexpected_retirement")
    result = db.execute(update(Envelope).where(Envelope.operation_id == op_id, Envelope.account_id == aid,
        Envelope.state == "strm_synced", Envelope.last_error.is_(None)).values(last_error=IN_FLIGHT))
    if result.rowcount != 1:
        raise target.Blocked("retirement_not_ready")
    db.commit()


def checkpoint_recycle(db, aid, targets):
    key = db.info.pop("retiring_operation", None)
    if not key:
        return
    op_id, path, fid = key
    if len(targets) != 1 or (targets[0]["path"], targets[0]["fid"]) != (path, fid):
        raise target.Blocked("unexpected_retirement")
    result = db.execute(update(Envelope).where(Envelope.operation_id == op_id, Envelope.account_id == aid,
        Envelope.state == "strm_synced", Envelope.last_error == IN_FLIGHT)
        .values(state="source_retired", last_error=None))
    if result.rowcount != 1:
        raise target.Blocked("retirement_checkpoint_failed")


def recycle_verified(db, row, src, dest):
    from app.services import drive_trash
    from app.services.storage_mutation_envelope import _locked

    if row.source_kind not in ("native_sync", "library_migrate"):
        raise target.Blocked("unauthorized_recycle")
    key, aid, target_id, kind = row.operation_id, row.account_id, row.target_account_id, row.source_kind
    db.commit()
    # Fresh readback on recovery, outside the database write transaction.
    _, source = drive_trash._load_account_and_adapter(db, aid)
    _, destination = drive_trash._load_account_and_adapter(db, target_id)
    db.commit()
    _confirm_file(destination, dest)
    _confirm_file(source, src)
    row = _locked(db, key)
    if row.state != "strm_synced" or row.last_error == IN_FLIGHT:
        db.rollback()
        return
    account, op = target.verify(db, row, dest, src)
    target.sync_and_check(db, account, op, write=False)
    # Never replay an ambiguous external acknowledgement. The trash event commits the
    # source retirement and the envelope together before downstream notifications.
    db.commit()
    db.info["retiring_operation"] = (key, src["path"], src["fid"])
    try:
        result = drive_trash.trash_drive_files(db, account_id=aid, fids=[src["fid"]],
            path_hints={src["fid"]: src["path"]}, dry_run=False, confirm=True, permanent=False,
            require_safe_trash=True, sync_strm_delete=False, adapter_override=source,
            deleted_by="sync_task" if kind == "native_sync" else kind, reason="目标与播放链接已核验")
        if result.get("trashed_count") != 1 or db.info.get("retiring_operation"):
            raise target.Blocked("no_valid_source" if not result.get("targets") else "retirement_unconfirmed")
        db.commit()
    except Exception as exc:
        db.rollback()
        current = _locked(db, key)
        if current.last_error == IN_FLIGHT:
            logger.warning("回收站回执未确认，暂停自动删源并等待核对 account=%s", aid)
            raise
        if current.state == "strm_synced":
            from app.core.errors import ApiError
            reason = exc.code if isinstance(exc, ApiError) else (
                str(exc) if isinstance(exc, target.Blocked) else type(exc).__name__)
            current.state, current.last_error = "failed_precheck", "precheck:" + reason[:128]
            logger.warning("回收前校验未通过 account=%s reason=%s", aid, current.last_error)
        db.commit()
    finally:
        db.info.pop("retiring_operation", None)


def run_wave2_recovery(session_factory=None, *, cancel_event=None, limit=None):
    from app.db.session import SessionLocal
    from app.services.storage_mutation_envelope import ACTIVE, resume_envelope

    factory = session_factory or SessionLocal
    cursor = completed = pending = 0
    while not (cancel_event and cancel_event.is_set()):
        with factory() as db:
            query = select(Envelope.id, Envelope.operation_id).where(Envelope.state.in_(ACTIVE))
            if limit:
                query = query.where(Envelope.last_error.is_distinct_from(IN_FLIGHT)).order_by(
                    Envelope.updated_at, Envelope.id).limit(limit)
            else:
                query = query.where(Envelope.id > cursor).order_by(Envelope.id).limit(100)
            batch = db.execute(query).all()
        if not batch:
            break
        for cursor, key in batch:
            if cancel_event and cancel_event.is_set():
                break
            try:
                with factory() as db:
                    state = resume_envelope(db, key)
            except Exception as exc:
                logger.warning("恢复存储变更失败 id=%d (%s)", cursor, type(exc).__name__)
                state = "retry"
            if state == "completed":
                completed += 1
            elif state != "aborted":
                pending += 1
        if limit:
            break
    return {"ok": not pending, "completed": completed, "pending": pending}


def clean_source_output(db, row, src, dest):
    from app.models.drive_account import DriveAccount
    from app.services.dl302_strm_parts.ownership import Ownership
    from app.services.dl302_strm_parts.incremental_ops import apply_incremental_strm_ops, IncrementalStrmOp

    config = target.strm.load_effective_strm_config(db, create_if_missing=False)
    if not target.strm_configured(config) or target.cached(db, row.account_id, src["path"]):
        return
    source, account = db.get(DriveAccount, row.account_id), db.get(DriveAccount, row.target_account_id)
    if not source or not account:
        return
    owners = Ownership(db, config, source)
    old = owners.project(source, src["path"], deleting=True)
    new = Ownership(db, config, account).project(account, dest["path"], deleting=True)
    if not old or (new and old.rel == new.rel):
        return
    result = apply_incremental_strm_ops(db, account=source,
        ops=[IncrementalStrmOp("delete", src["path"], fid=src["fid"])], trigger="storage_envelope")
    if not result.get("ok") or not result.get("applied"):
        raise target.Blocked("source_strm_cleanup_failed")
