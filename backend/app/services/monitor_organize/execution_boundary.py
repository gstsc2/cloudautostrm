"""Source identity and scan state shared by the monitor API and workers."""

import hashlib
import json
from pathlib import Path
import posixpath

from sqlalchemy import delete, event, inspect, select

from app.core.errors import bad_request
from app.db.session import session_scope
from app.models.drive_account import DriveAccount
from app.models.monitor_file_record import MonitorFileRecord
from app.models.monitor_organize_override import MonitorOrganizeOverride
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.services.monitor_organize import scanner

SCOPE_FIELDS = ("account_name", "source_type", "dir_path", "recursive")


def source_scope(source):
    return tuple(getattr(source, key) for key in SCOPE_FIELDS)


def _object_fields(entry):
    from app.services import trash_verification

    fields = trash_verification.object_identity(entry)
    for key in ("file_size", "fileSize", "bytes"):
        if entry.get(key) is not None:
            fields.setdefault("size", entry[key])
    if "size" in fields:
        size = fields["size"]
        if isinstance(size, bool) or not str(size).isdigit():
            raise ValueError("无效的网盘文件大小")
        fields["size"] = int(size)
    for key in ("md5", "sha1", "sha256"):
        if entry.get(key):
            fields[key] = entry[key]
    return fields


def provider_file_identity(adapter, path, fid, *, parent_fid=None):
    """Bind a live file listing to the provider's object metadata, never a signed URL."""
    from app.extensions.adapters.base_adapter import parse_remote_timestamp_ms
    from app.services import trash_verification
    from . import applier, local_adapter

    parent, name = posixpath.split(path)
    parent_fid = parent_fid or applier.resolve_fid_with_fallback(adapter, parent or "/")
    if not parent_fid or not fid:
        raise ValueError("无法确认文件标识或目录")
    matches = [e for e in applier._list_entries(adapter, parent_fid, strict=True) if applier._entry_name(e) == name]
    if len(matches) != 1 or applier._entry_is_dir(matches[0]):
        raise ValueError("文件缺失或同名条目不唯一")
    entry = matches[0]
    live = entry.get("fid") or entry.get("fs_id") or entry.get("file_id") or entry.get("id")
    if not live or applier._norm_compare_fid(live) != applier._norm_compare_fid(fid):
        raise ValueError("文件标识已变化")
    if isinstance(adapter, local_adapter.LocalAdapter):
        from app.core.path_utils import media_identity

        identity = media_identity(Path(live))
        identity.pop("path", None)
        return identity

    identity = _object_fields(entry)
    if applier._is_path_fid(fid):
        # OpenList listings omit hashes and signatures. get_fids uses a live /fs/get.
        found = list(adapter.get_fids([path]) or [])
        if (len(found) != 1 or found[0].get("fid") != path or fid != path
                or found[0].get("file_path", path) != path or applier._entry_is_dir(found[0])):
            raise ValueError("文件路径或类型已变化")
        details = _object_fields(found[0])
        if any(identity[k] != details[k] for k in identity.keys() & details.keys() if k != "modified"):
            raise ValueError("目录与文件身份不一致")
        identity.update(details)
        if not (trash_verification._has_object_identity(identity, path)
                or "size" in identity and parse_remote_timestamp_ms(identity.get("modified"))):
            raise ValueError("缺少可核实的网盘对象身份")
    else:
        identity["fid"] = str(fid)
    return identity


def storage_generation(db, source, *, lock=False):
    """Bind path FIDs to the account incarnation without persisting credentials."""
    account = None
    if source.source_type != "local":
        query = select(DriveAccount.id, DriveAccount.drive_type, DriveAccount.credential_epoch,
                       DriveAccount.cookie, DriveAccount.config_json).where(DriveAccount.name == source.account_name)
        row = db.execute(query.with_for_update() if lock else query).one_or_none()
        if row:
            # Other providers rotate session tokens during ordinary reads.
            account = tuple(row if row.drive_type.lower() == "openlist" else row[:3])
    payload = [source.id, *source_scope(source), account]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()


def require_plan_scope(db, task, source_id, generation, *, reserve_writer=False):
    """Workers must already own the plan lease before locking account rows."""
    if reserve_writer:
        # SQLite ignores FOR UPDATE. Reserve the writer across validation and mutation.
        connection = db.connection()
        if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
    db.refresh(task, attribute_names=["source_id"], with_for_update=True)
    source = db.get(MonitorSource, source_id, populate_existing=True, with_for_update=True)
    if (not source or task.source_id != source_id or not generation
            or generation != storage_generation(db, source, lock=True)):
        raise bad_request("MONITOR_SOURCE_PATH", "监控范围或网盘账号已更改，请重新生成计划")


def check_override_scope(db, task, run, item):
    db.flush()
    try:
        stats = json.loads(run.stats_json or "{}")
    except ValueError as exc:
        raise bad_request("MONITOR_SOURCE_PATH", "无法确认原监控范围，请重新生成计划") from exc
    if run.task_id != task.id or item.run_id != run.id or not isinstance(stats, dict):
        raise bad_request("MONITOR_SOURCE_PATH", "计划与监控任务不匹配，请重新生成计划")
    require_plan_scope(db, task, run.source_id, stats.get("storage_generation"), reserve_writer=True)


def _clear_locked(connection, task_ids):
    # FIDs are only unique within the original storage. Invalidate in the
    # same transaction, including edits made outside the source settings API.
    connection.execute(delete(MonitorOrganizeOverride).where(
        MonitorOrganizeOverride.task_id.in_(task_ids), MonitorOrganizeOverride.locked.is_(True),
    ))


@event.listens_for(MonitorSource, "after_update")
def _source_changed(mapper, connection, source):
    attrs = inspect(source).attrs
    if any(attrs[key].history.has_changes() for key in SCOPE_FIELDS):
        _clear_locked(connection, select(MonitorOrganizeTask.id).where(MonitorOrganizeTask.source_id == source.id))


@event.listens_for(MonitorOrganizeTask, "after_update")
def _task_rebound(mapper, connection, task):
    if inspect(task).attrs.source_id.history.has_changes():
        _clear_locked(connection, [task.id])


@event.listens_for(DriveAccount, "after_delete")
def _account_removed(mapper, connection, account):
    # A later account can reuse this name with a different ID.
    _clear_account_locks(connection, [account.name])


@event.listens_for(DriveAccount, "after_update")
def _account_changed(mapper, connection, account):
    attrs = inspect(account).attrs
    keys = ("id", "name", "drive_type", "credential_epoch")
    if (account.drive_type or "").lower() == "openlist":
        keys += ("_cookie_stored", "_config_json_stored")
    if any(attrs[key].history.has_changes() for key in keys):
        _clear_account_locks(connection, [account.name, *attrs.name.history.deleted])


def _clear_account_locks(connection, names):
    _clear_locked(connection, select(MonitorOrganizeTask.id).join(MonitorSource).where(
        MonitorSource.source_type != "local", MonitorSource.account_name.in_(names),
    ))


def check_scan_scope(db, source):
    """A standalone scan releases its transaction while listing the drive."""
    previous = source_scope(source)
    db.refresh(source, attribute_names=SCOPE_FIELDS, with_for_update=True)
    if source_scope(source) != previous:
        raise bad_request("MONITOR_SOURCE_PATH", "监控范围已更改，请重新扫描")


def update_source_config(db, source, changes):
    from .runner import is_task_running

    changed = any(key in changes and changes[key] != getattr(source, key) for key in SCOPE_FIELDS)
    if changed and any(is_task_running(task.id, db=db) for task in source.tasks):
        raise bad_request("MONITOR_TASK_ALREADY_RUNNING", "请等待整理完成或先停止任务，再更改监控范围")
    for key, value in changes.items():
        setattr(source, key, value)
    if not changed:
        return False
    source.last_scan_at = source.last_scan_summary = source.last_error = None
    db.flush([source])
    db.execute(delete(MonitorFileRecord).where(
        MonitorFileRecord.source_id == source.id, MonitorFileRecord.status != "applied",
    ))
    return True


def settle_threshold(source):
    scans = int(getattr(source, "settle_scans", 0) or 0)
    offline = str(getattr(source, "source_type", "")).strip().lower() == "offline"
    return 2 if offline and scans <= 0 else scans


def scan_for_plan(db, ctx, trigger, dirty_rel_dirs):
    if not ctx.dry_run:
        return scanner.scan_source(db, ctx.source, ctx.adapter, root_fid=ctx.root_fid,
                                   trigger=trigger, dirty_rel_dirs=dirty_rel_dirs)

    # A preview must not seed pending records, count a stable observation or
    # publish a cursor. Closing the private session discards the scanner's flush.
    if settle_threshold(ctx.source):
        with session_scope(bind=db.get_bind(), auto_commit=False) as preview:
            return scanner.scan_source(preview, ctx.source, ctx.adapter, root_fid=ctx.root_fid)

    # Preserve the ordinary preview's plan/fingerprint links without publishing
    # the scanner's after-commit cursor or crediting future settle checks.
    with db.begin_nested():
        outcome = scanner.scan_source(db, ctx.source, ctx.adapter, root_fid=ctx.root_fid)
        for record in outcome.seen:
            if record.stable_scans:
                record.stable_scans -= 1
        return outcome
