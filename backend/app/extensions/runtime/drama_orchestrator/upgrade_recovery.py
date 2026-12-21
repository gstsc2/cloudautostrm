"""Recover a confirmed save whose final name was held by an older episode."""
from __future__ import annotations

import json
import posixpath
from uuid import uuid4

from app.core.net_safety import scrub_sensitive_text
from app.db.session import session_scope
from app.models.drive_account import DriveAccount
from app.models.task import Task
from app.services.account_write_coordinator import acquire_account_write, normalize_account_key
from app.services.monitor_organize import applier

_KEY = "pending_upgrade_rename"


def _task_id(executor):
    return int(executor.task_data.get("task_id") or 0)


def _load(db, executor, lock=False):
    row = db.get(Task, _task_id(executor), with_for_update=lock)
    if row is None:
        raise ValueError("找不到追剧任务，无法保存恢复记录")
    return row, json.loads(row.extra_json or "{}")


def prepare(executor, *, account_id, account_name, drive, source, target, saved_fid, old_fid,
            old_path, size, relation, quality):
    if not _task_id(executor) or not source or not target or target == source:
        raise ValueError("无法确认改名任务或文件路径")
    intent = dict(token=uuid4().hex, acc_id=account_id, account=account_name, drive=_drive(drive),
                  old_fid=old_fid, old_full_path=old_path, new_size=int(size or 0),
                  saved_fid=saved_fid, source=source, target=target, relation=relation, quality=quality)
    with session_scope() as db:
        row, extra = _load(db, executor, True)
        if extra.get(_KEY):
            raise ValueError("上一次洗版改名尚未完成")
        if not _bound(executor, row, intent):
            raise ValueError("追剧账号或保存目录与任务不一致")
        extra[_KEY] = intent
        row.extra_json = json.dumps(extra, ensure_ascii=False)
    executor._pending_upgrade_strm_sync = intent
    return intent


def abort(executor, token):
    """仅撤销本次尚未生效的删旧意图，保留两个文件及其他任务状态。"""
    with session_scope() as db:
        row, extra = _load(db, executor, True)
        if not token or (extra.get(_KEY) or {}).get("token") != token:
            return False
        del extra[_KEY]
        row.extra_json = json.dumps(extra, ensure_ascii=False)
    if (getattr(executor, "_pending_upgrade_strm_sync", None) or {}).get("token") == token:
        executor._pending_upgrade_strm_sync = None
    return True


def _unchanged(pending, source, landed):
    from app.services.monitor_organize.recovery import _fid
    return bool(source and landed and pending["old_fid"] and pending["saved_fid"]
                and _fid(source) == pending["saved_fid"] and _fid(landed) == pending["old_fid"])


def abort_if_unchanged(executor, pending, parent):
    from app.services.monitor_organize.recovery import _lookup
    try:
        entries = applier._list_entries(executor.adapter, parent, strict=True)
        source = _lookup(entries, posixpath.basename(pending["source"]))
        landed = _lookup(entries, posixpath.basename(pending["target"]))
        if _unchanged(pending, source, landed):
            abort(executor, pending["token"])
    except Exception as exc:
        executor._line(f"WARN: 未能核实两版文件，保留恢复记录。{scrub_sensitive_text(str(exc))}")


def _drive(value):
    return "cloud189" if value == "189" else value


def _bound(executor, task, pending):
    data = executor.task_data
    account = data.get("_runtime_account_name") or data.get("account_name")
    from app.services.drama_autosource_ephemeral import is_linkless_autosource
    automatic = is_linkless_autosource(task) and "selected_fids" not in (data.get("extra") or {})
    base = str((data.get("savepath") if automatic else task.savepath) or "").rstrip("/")
    src, dst = pending["source"], pending["target"]
    drive = getattr(executor.adapter, "DRIVE_TYPE", "") or data.get("_runtime_drive_type")
    return (bool(base) and account == pending["account"] and (_drive(drive) == _drive(pending["drive"]))
            and int(data.get("_runtime_account_id") or 0) == pending["acc_id"]
            and (automatic or not task.account_name or task.account_name == account)
            and (getattr(executor.adapter, "account_name", "") or account) == account
            and str(data.get("savepath") or "").rstrip("/") == base
            and src.startswith(base + "/") and posixpath.dirname(src) == posixpath.dirname(dst)
            and all(posixpath.normpath(p) == p and "\\" not in p for p in (src, dst)))


def _check_account(db, pending):
    account = db.get(DriveAccount, pending["acc_id"])
    if not account or not account.enabled or account.name != pending["account"] or _drive(account.drive_type) != _drive(pending["drive"]):
        raise ValueError("洗版账号已变更")
    return account


def finish(executor, pending, final_fid):
    from app.services.drama_episode_slot import sync_strm_after_cross_format_wash
    from app.services.drama_quality_policy import record_upgraded_episode, normalize_quality_state
    from app.services.media_lineage.store import relocate_lineage
    from app.services.dl302_strm_parts.media_refresh import refresh_media_for_same_name_upgrade

    target = pending["target"]
    parent = applier.path_to_fid(executor.adapter, posixpath.dirname(target))
    entry = {}
    if not parent or not applier.verify_move_landed(
            executor.adapter, parent, moved_fid=final_fid, expected_name=posixpath.basename(target),
            verified_entry=entry)[0]:
        raise OSError("尚未确认洗版改名成功，保留待同步记录")
    if pending["new_size"] and applier._entry_size(entry) != pending["new_size"]:
        raise OSError("洗版落盘大小不符，保留恢复记录")
    with session_scope() as db:
        task, extra = _load(db, executor, True)
        if (extra.get(_KEY) or {}).get("token") != pending["token"] or not _bound(executor, task, pending):
            raise ValueError("洗版恢复记录已变更")
        account = _check_account(db, pending)
        result = sync_strm_after_cross_format_wash(
            db, account=account, old_full_path=pending["old_full_path"], old_fid=pending["old_fid"],
            new_full_path=target, new_fid=final_fid, new_size=pending["new_size"],
            updated_at_remote=entry.get("updated_at") or entry.get("server_mtime") or entry.get("last_modified"),
            trigger="drama_quality_upgrade")
        upsert = result.get("upsert_res") or {}
        if (upsert.get("ok") is False or upsert.get("needs_full_rebuild")
                or upsert.get("reason") == "full_sync_in_progress"):
            raise OSError("洗版 STRM 尚未同步")
        relocate_lineage(db, account, pending["saved_fid"], pending["source"], final_fid, target,
                         replaced_fid=pending["old_fid"])
        db.expunge(account)
        q = pending["quality"]
        state = normalize_quality_state(extra.get("quality_state") or executor.quality_state)
        for current in (state, executor.quality_state):
            record_upgraded_episode(current, q["ep_key"], from_quality=q["old"], to_quality=q["new"],
                                    old_name=posixpath.basename(pending["old_full_path"]),
                                    new_name=posixpath.basename(target), old_deleted=True)
            current.get("pending_episodes", {}).pop(q["ep_key"], None)
        extra["quality_state"] = state
        extra.pop(_KEY)
        task.extra_json = json.dumps(extra, ensure_ascii=False)
    executor.quality_state_dirty = True
    executor.quality_upgrade_count += 1
    executor.quality_upgraded_details.append(dict(
        ep_key=q["ep_key"], from_quality=q["old"], to_quality=q["new"], old_path=pending["old_full_path"],
        old_fid=pending["old_fid"], new_path=target, new_fid=final_fid, old_deleted=True, skip_delete_reason=""))
    from app.services import core_client
    core_client.notify_cas_source_lifecycle_change(
        event="upgrade_replace", account_id=pending["acc_id"], rel_paths=[pending["old_full_path"]],
        new_rel_path=target)
    executor._pending_upgrade_strm_sync = None
    if pending["relation"] == "exact_same_path":
        with session_scope() as refresh_db:
            refresh_media_for_same_name_upgrade(refresh_db, account=account, media_path=target,
                                                fallback_dir=posixpath.dirname(target))


def resume(executor):
    """Replay before another transfer. A replay never removes an occupied target."""
    if not _task_id(executor) or executor.task_data.get("_cross_drive_trial"):
        return
    with session_scope(auto_commit=False) as db:
        task = db.get(Task, _task_id(executor))
        if not task:
            return
        pending = json.loads(task.extra_json or "{}").get(_KEY)
        if not pending:
            return
        _check_account(db, pending)
        if not _bound(executor, task, pending):
            raise ValueError("洗版待恢复，账号或保存目录已更改")
    src, dst = pending["source"], pending["target"]
    origin, target = posixpath.basename(src), posixpath.basename(dst)
    with acquire_account_write(normalize_account_key(pending["account"]), paths=[src, dst], owner="drama:resume"):
        parent = applier.path_to_fid(executor.adapter, posixpath.dirname(src))
        if not parent:
            raise OSError("待恢复的目录无法访问")
        entries = applier._list_entries(executor.adapter, parent, strict=True)
        from app.services.monitor_organize.recovery import _lookup, _fid
        source, landed = _lookup(entries, origin), _lookup(entries, target)
        fid = pending["saved_fid"]
        if _unchanged(pending, source, landed):
            abort(executor, pending["token"])
            return
        if source and not landed and _fid(source) == fid:
            if not executor._rename_one(fid=fid, origin=origin, target=target):
                raise OSError("洗版改名待重试")
            fid = executor._last_renamed_fid or fid
        elif landed and not source and _fid(landed) == applier._derive_renamed_fid(fid, target, None):
            fid = _fid(landed)
        else:
            raise OSError("待恢复文件标识不符或目标仍被占用，已保留两版")
        finish(executor, pending, fid)


def recycle_resave_dir(executor, path, fid):
    from app.services import delete_protection, drive_trash

    data = executor.task_data
    drive = _drive(data.get("_runtime_drive_type") or getattr(executor.adapter, "DRIVE_TYPE", ""))
    aid = int(data.get("_runtime_account_id") or 0)
    name = data.get("_runtime_account_name") or data.get("account_name")
    if not drive_trash.get_drive_safe_trash_capability(drive)[0] or not aid or not name:
        executor._line("WARN: 当前账号不支持安全回收或身份不明确，保留旧目录")
        return False
    try:
        with acquire_account_write(normalize_account_key(name), paths=[path], owner="drama:resave"):
            with session_scope(auto_commit=False) as db:
                account = db.get(DriveAccount, aid)
                if (not account or account.name != name or account.drive_type != drive
                        or (getattr(executor.adapter, "account_name", "") or name) != name
                        or _drive(getattr(executor.adapter, "DRIVE_TYPE", "") or drive) != drive):
                    raise ValueError("账号不一致")
                delete_protection.assert_no_protected_delete_conflicts(db, account_id=aid, paths=[path])
                db.commit()
                receipt = drive_trash.trash_drive_files(
                    db, account_id=aid, fids=[fid], path_hints={fid: path}, adapter_override=executor.adapter,
                    require_safe_trash=True, confirm=True, dry_run=False, permanent=False,
                    deleted_by="drama", trigger="drama:delete_then_resave", reason="追剧子目录重新转存")
                if receipt.get("ok") and receipt.get("trashed_count") == 1:
                    return True
                raise OSError("网盘未确认目录已安全回收")
    except Exception as exc:
        executor._line(f"WARN: 未确认旧目录已安全回收，停止重存。{scrub_sensitive_text(str(exc))}")
        return False
