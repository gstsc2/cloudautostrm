"""One file pair per operation. Source projection and its checkpoint commit together."""

from __future__ import annotations

import json
import logging
import posixpath

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.models.storage_mutation_envelope import StorageMutationEnvelope as Envelope
from app.services.media_lineage.store import savepoint
from app.services import delete_protection, storage_mutation_cache, storage_mutation_target as target

logger = logging.getLogger(__name__)
ACTIVE = ("pending", "target_verified", "strm_failed", "strm_synced", "source_retired")
IN_FLIGHT = "provider_retirement_unconfirmed"


def _encode(item, fields):
    path = item["path"]
    if (not path.startswith("/") or path.startswith("//") or path == "/" or "\\" in path
            or posixpath.normpath(path) != path or "\x00" in path or item.get("is_dir")):
        raise ValueError("Expected one absolute cloud file path")
    return json.dumps({k: item[k] for k in fields if k in item}, sort_keys=True, ensure_ascii=False)


def stage_envelope(db, *, operation_id, source_kind, account_id, target_account_id, created, removed):
    """Stage with target evidence in the caller's transaction. Never infer removal from refresh events."""
    operation_id, source_kind = operation_id.strip(), source_kind.strip()
    if not created or not removed or source_kind in {"refresh", "media_refresh", "prewarm"}:
        return None
    if not 0 < len(operation_id) <= 64 or not 0 < len(source_kind) <= 64:
        raise ValueError("Invalid operation identity")
    if min(account_id, target_account_id) <= 0 or not str(removed.get("fid") or "").strip():
        raise ValueError("Missing source identity")
    fields = dict(source_kind=source_kind, account_id=account_id, target_account_id=target_account_id,
        created_json=_encode(created, ("path", "fid", "size", "sync_task_id", "lineage_id")),
        removed_json=_encode(removed, ("path", "fid", "size", "source_version", "recycle")))
    query = select(Envelope).where(Envelope.operation_id == operation_id)
    row = db.scalar(query)
    if row is None:
        try:
            with savepoint(db):
                row = Envelope(operation_id=operation_id, state="pending", **fields)
                db.add(row)
                db.flush()
        except IntegrityError:
            row = db.scalar(query.with_for_update())
            if row is None:
                raise
    if row.operation_id != operation_id or any(getattr(row, k) != v for k, v in fields.items()):
        raise ValueError("Conflicting operation identity")
    return row


def _locked(db, key):
    # Acquire SQLite's writer lock before reading. FOR UPDATE alone is a no-op there.
    if db.get_bind().dialect.name == "sqlite":
        db.execute(update(Envelope).where(Envelope.operation_id == key, Envelope.state.in_(ACTIVE))
                   .values(state=Envelope.state, updated_at=Envelope.updated_at))
    row = db.scalar(select(Envelope).where(Envelope.operation_id == key).with_for_update()
                    .execution_options(populate_existing=True))
    if not row or row.operation_id != key:
        raise ValueError("Unknown operation")
    return row


def abort_envelope(db, key):
    row = _locked(db, key)
    if row.state in (*ACTIVE[:-1], "failed_precheck") and row.last_error != IN_FLIGHT:
        row.state = "aborted"
    db.commit()
    return row.state


def _retry(db, key, state, error):
    db.rollback()
    row = _locked(db, key)
    if row.state == state and row.last_error != IN_FLIGHT:
        if state in ("target_verified", "strm_synced"):
            row.state = "strm_failed"
        row.retry_count += 1
        row.last_error = error[:750]
        logger.warning("存储变更待重试 id=%s state=%s reason=%s", row.id, row.state, row.last_error)
    db.commit()
    return row.state


def resume_envelope(db, operation_id):
    """Run in a dedicated session after the producer's commit. Recheck all gates on every retry."""
    if db.new or db.dirty or db.deleted or db.in_transaction():
        raise ValueError("A fresh session is required for committed target verification")
    while True:
        row = _locked(db, operation_id)
        state = row.state
        if state not in ACTIVE or row.last_error == IN_FLIGHT:
            db.rollback()
            return state
        try:
            dest, src = json.loads(row.created_json), json.loads(row.removed_json)
            if state == "source_retired":
                if src.get("recycle") and not (row.last_error or "").startswith("cache:"):
                    from app.services.storage_mutation_retirement import clean_source_output
                    clean_source_output(db, row, src, dest)
                    row.last_error = "cache:pending"
                paths = {row.account_id: [src["path"]]}
                paths.setdefault(row.target_account_id, []).append(dest["path"])
                db.commit()
                errors = storage_mutation_cache.invalidate_accounts(db.get_bind(), paths.keys(), paths)
                if errors:
                    return _retry(db, operation_id, state, "cache:" + ",".join(errors))
                row = _locked(db, operation_id)
                if row.state == state:
                    row.state, row.last_error = "completed", None
                db.commit()
                return "completed"
            account, op = target.verify(db, row, dest, src)
            if state == "pending":
                row.state = "target_verified"
            elif state in ("target_verified", "strm_failed"):
                target.sync_and_check(db, account, op, write=True)
                row.state = "strm_synced"
            else:
                target.sync_and_check(db, account, op, write=False)
                if src.get("recycle"):
                    from app.services.storage_mutation_retirement import recycle_verified
                    recycle_verified(db, row, src, dict(dest, fid=op.fid, size=op.file_size))
                    continue
                snapshot = {src["path"]: (src["fid"], src.get("source_version", ""))}
                delete_protection.retire_sources(db, row.account_id, [src], snapshot)
                row.state = "source_retired"
            row.last_error = None
            db.commit()
        except Exception as exc:
            reason = str(exc) if isinstance(exc, target.Blocked) else type(exc).__name__
            return _retry(db, operation_id, state, reason)
