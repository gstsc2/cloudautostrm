"""Notify both data planes only after ownership commits."""

import logging
import os
from urllib.parse import unquote, urlsplit

from sqlalchemy import event, select
from sqlalchemy.orm import Session

from app.models.drive_account import DriveAccount
from app.services import builtin_extensions, playback_sync

logger = logging.getLogger(__name__)


def invalidate_accounts(bind, accounts, paths=None) -> list[str]:
    ids = sorted({int(a) for a in accounts if a and int(a) > 0})
    if not ids:
        return []
    errors = []
    if os.getenv("DATAPLANE_UDS_ADDR", "").strip():
        try:
            with Session(bind) as reader:
                ack = playback_sync.push_storage_snapshot(db=reader)
            if not (ack and ack.get("ok") is True and ack.get("protocol_version") == 2 and ack.get("applied") is True):
                errors.append("uds_snapshot_unconfirmed")
        except Exception as exc:
            errors.append("uds_snapshot_" + type(exc).__name__)
        for aid in ids:
            try:
                result = playback_sync.evict_storage_account(account_id=aid)
                if not result or result.get("ok") is not True or result.get("protocol_version", 2) != 2:
                    errors.append(f"uds_evict_unconfirmed_{aid}")
            except Exception as exc:
                errors.append(f"uds_evict_{aid}_" + type(exc).__name__)
    else:
        logger.debug("Go 数据面未配置，跳过本机缓存失效 (not_configured)")
    try:
        with Session(bind) as reader:
            enabled = builtin_extensions.is_builtin_module_enabled(reader, "edge_gateway")
            drives = dict(reader.execute(select(DriveAccount.id, DriveAccount.drive_type)
                                         .where(DriveAccount.id.in_(ids))).all()) if enabled else {}
        if enabled:
            for aid in ids:
                try:
                    result = playback_sync.dispatch_storage_edge(event="path_mutated", drive_type=drives.get(aid, ""),
                        account_id=aid, paths=(paths or {}).get(aid, []), clear_all=False, db_engine=bind)
                    if not result or result.get("ok") is not True or result.get("failed"):
                        errors.append(f"edge_unconfirmed_{aid}")
                except Exception as exc:
                    errors.append(f"edge_{aid}_" + type(exc).__name__)
    except Exception as exc:
        errors.append("edge_config_" + type(exc).__name__)
    if errors:
        logger.warning("存储变更缓存失效待重试 accounts=%s reason=%s", ids, ",".join(errors))
    return errors


def playback_path(url):
    path = urlsplit(url).path
    for route in ("/dl2/", "/dl/"):
        if route in path:
            return "/" + unquote(path.split(route, 1)[1].partition("/")[2])
    return ""


def record_switch(changes, old, new, path, old_path=None):
    if old and new and old != new:
        changes.setdefault(old, set()).add(old_path or path)
        changes.setdefault(new, set()).add(path)


def notify_switches(bind, changes):
    paths = {aid: sorted(filter(None, values)) for aid, values in changes.items()}
    errors = invalidate_accounts(bind, paths.keys(), paths)
    if errors:
        logger.warning("STRM 切换后缓存未确认 accounts=%s errors=%s", sorted(paths), errors)
    return errors


def _committed(db):
    if not db.in_nested_transaction() and (changes := db.info.pop("strm_switches", None)):
        from app.services.background_jobs import background_job_manager

        bind = db.get_bind()
        if background_job_manager.submit_ephemeral(lambda: notify_switches(bind, changes), name="strm-switch") is None:
            logger.warning("STRM 切换缓存通知未入队 accounts=%s", sorted(changes))


def _rolled_back(db):
    if not db.in_nested_transaction():
        db.info.pop("strm_switches", None)


def schedule_owner_invalidation(db, ids):
    if not event.contains(db, "after_commit", _committed):
        event.listen(db, "after_commit", _committed)
        event.listen(db, "after_rollback", _rolled_back)
    pending = db.info.setdefault("strm_switches", {})
    for aid in ids:
        pending.setdefault(aid, set()).update(ids[aid] if isinstance(ids, dict) else ())
