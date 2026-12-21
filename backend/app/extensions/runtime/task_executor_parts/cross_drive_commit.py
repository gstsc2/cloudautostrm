"""No network calls in the compare-and-switch transaction."""
from __future__ import annotations

import json

from sqlalchemy import select, update
from sqlalchemy.orm import lazyload
from sqlalchemy.orm.attributes import set_committed_value

from app.models.task import Task
from app.services.drama_cross_drive import backup_urls, json_object, targets
from app.services.drama_cross_progress import preserve_cold_entries, switch_metadata
from app.services.invalid_share_links import list_invalid_shareurls
from app.services.task_share_links import promote_link, remember_landing


class SwitchConflict(RuntimeError):
    pass


def _snapshot(row):
    return {column.key: getattr(row, column.key) for column in Task.__table__.columns}


def _load(db, tid, *, lock=False):
    stmt = select(Task).options(lazyload(Task.executions)).where(Task.id == tid)
    if lock:
        from app.services.drama_writer_scope import guard_callbacks
        guard_callbacks(db, [tid])
        if db.get_bind().dialect.name == "sqlite":
            # SQLite ignores FOR UPDATE. Acquire its writer lock before reading the generation.
            db.execute(update(Task).where(Task.id == tid).values(updated_at=Task.updated_at))
        stmt = stmt.with_for_update()
    return db.scalar(stmt.execution_options(populate_existing=True))


def _same_configuration(task, row):
    for key, value in _snapshot(row).items():
        if key in {"updated_at", "shareurl_list_json"}:  # same-drive health writes
            continue
        given = getattr(task, key)
        if key == "addition_json":
            given, value = json.loads(given or "{}"), json.loads(value or "{}")
        if key == "extra_json":
            given, value = json_object(given), json_object(value)
            if given.get("allow_once") is True:
                for transient in ("allow_once", "runweek"):
                    given.pop(transient, None)
                    value.pop(transient, None)
        if given != value:
            return False
    return True


def prepare(db, task, urls):
    row = _load(db, task.id)
    if row is None or not _same_configuration(task, row):
        raise SwitchConflict("任务设置已被修改，本次不切换备用链接")
    if json_object(row.extra_json).get("pending_upgrade_rename"):
        raise SwitchConflict("当前账号仍有待恢复的洗版改名，暂不切换备用账号")
    dead = list_invalid_shareurls(db, shareurls=urls)
    candidates = [(url, dest) for url in backup_urls(row) if url in urls and url not in dead
                  for dest in targets(db, row, url)]
    return _snapshot(row), candidates


def _locked_task(db, snapshot):
    row = _load(db, snapshot["id"], lock=True)
    if row is None or _snapshot(row) != snapshot:
        raise SwitchConflict("转存期间任务已被修改，已保留您的新设置，没有切换备用链接")
    return row


def binding_version(snapshot):
    from hashlib import sha256

    keys = ("task_uid", "taskname", "tmdb_id", "tmdb_media_type", "tmdb_episode_group_id",
            "episode_order_mode", "shareurl", "account_name", "savepath", "pattern", "replace")
    extra = json_object(snapshot["extra_json"])
    values = [snapshot.get(k) for k in keys] + [extra.get("target_season"),
                                               json_object(extra.get("auto_search")).get("target_season")]
    return sha256(json.dumps(values).encode()).hexdigest()


def persist_trial(db, snapshot, url, operation, *, timeout=False):
    """先提交派发凭据。超时按操作号补记，不依赖可变的任务配置。"""
    from app.services import drama_share_repair_gates as gates

    row = _load(db, snapshot["id"], lock=True)
    if row is None or row.task_uid != snapshot["task_uid"]:
        raise SwitchConflict("任务已变化，试存已中止")
    state = json_object(json_object(json_object(row.extra_json).get("auto_search")).get("repair_state"))
    pending = state.get("pending_transfer")
    if pending and pending["operation"]["id"] != operation["id"]:
        raise SwitchConflict("另一次试存尚未完成")
    if timeout:
        if not pending:
            return None
        pending.update(operation=operation, status="receipt_timeout")
    else:
        if _snapshot(row) != snapshot:
            raise SwitchConflict("转存期间任务已被修改，停止派发")
        key = gates.canonical_share_key(url)
        path = operation["target_path"]
        state["pending_transfer"] = dict(
            operation=operation, idempotency_key=f"{row.id}:{key}:{path}", share_key=key,
            target_path=path, status="dispatched", dispatched_at=gates._now_iso(),
        )
    gates.update_task_repair_stage(row, state)
    db.flush()
    return _snapshot(row)


def invalidate_backup(db, snapshot, url, reason):
    from .drama_links_runner import _record_link_failure

    row = _locked_task(db, snapshot)
    _record_link_failure(db, row.id, url, reason, True)
    db.flush()
    return _snapshot(row)


def landing_identity(snapshot, url, dest, entries):
    return (binding_version(snapshot), url, dest.account_id, dest.epoch, dest.path,
            tuple((e.get("fid"), e.get("saved_fid"), e.get("origin_name"), e.get("target_name"))
                  for e in entries))


def commit_switch(db, executor, snapshot, url, dest, tree, *, proof=None, original_extra=None):
    entries = getattr(tree, "_transferred_history_entries", None)
    if not entries or proof != landing_identity(snapshot, url, dest, entries):
        raise SwitchConflict("备用链接缺少当前作品和目标目录的落地证明")
    row = _locked_task(db, snapshot)
    if url in list_invalid_shareurls(db, shareurls=[url]):
        raise SwitchConflict("备用链接已失效，已保留原任务设置")
    # 同步回执与销账在切换事务内一起提交。回滚时仍保留派发凭据。
    config = json_object(json_object(row.extra_json).get("auto_search"))
    if json_object(config.get("repair_state")).get("pending_transfer"):
        row.extra_json = original_extra
        db.flush()
    if dest not in targets(db, row, url, lock_id=dest.account_id):
        raise SwitchConflict("备用账号或保存目录已变化，已保留原任务设置")
    preserve_cold_entries(db, row)
    remember_landing(db, row, url, cross_drive=True)
    if not promote_link(db, row.id, url, source="auto_cross_drive"):
        raise SwitchConflict("备用链接已被移除，已保留原任务设置")
    from app.services.drama_progress_marks import Mark, scope_hash
    from app.services.drama_start_anchor import binding_version as active_version

    # A confirmed destination change preserves the same work and historical evidence.
    # Only the physical source binding is invalidated by promote_link.
    mark = db.get(Mark, row.id, with_for_update=True)
    previous_scope = scope_hash(row)
    extra = switch_metadata(db, row.id, dest)
    auto = json_object(json_object(row.extra_json).get("auto_search"))
    if auto:
        extra["auto_search"] = auto
    row.account_name, row.savepath = dest.name, dest.path
    row.extra_json = json.dumps(extra, ensure_ascii=False)
    if mark and mark.task_uid == row.task_uid and mark.scope_hash == previous_scope:
        mark.scope_hash = scope_hash(row)
        mark.binding_version = active_version(row)
    executor._persist_transferred_history(task=row, tree=tree, account_id=dest.account_id, session=db)
    db.flush()
    return _snapshot(row)


def apply_committed(task, data, saved, trial):
    # The caller may own a different Session. Do not schedule stale ORM writes on its next flush.
    for key, value in saved.items():
        set_committed_value(task, key, value)
    trial.pop("_cross_drive_trial", None)
    trial["extra"] = json.loads(saved["extra_json"])
    trial["shareurls"] = [link["url"] for link in json.loads(saved["shareurl_list_json"])]
    trial["_autoupdate_searched_in_prep"] = True
    data.clear()
    data.update(trial)
