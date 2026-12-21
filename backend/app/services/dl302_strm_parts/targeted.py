"""把定向 lsdir 的缓存差集交给已有 STRM 增量引擎。"""
from __future__ import annotations

from contextlib import nullcontext
import logging
import posixpath
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.session import SessionLocal
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as Cache
from app.services.dl302_strm_parts import incremental_ops
from app.services.lsdir_engine.cache_versions import match_paths, real_path
from app.services.drive_account_lsdir_cache import _escape_like, is_path_excluded

logger = logging.getLogger(__name__)
SNAPSHOT_LIMIT = 5000
LARGE = object()
STALE = object()


class Changes(list):
    def __init__(self, *, reason="", review_paths=()):
        super().__init__()
        self.reason = reason
        self.review_paths = tuple(review_paths)


def snapshot(account_id: int, targets, *, session=None):
    """非递归目标只取直属文件，显式递归目标按账号和路径前缀取子树。"""
    result = {}
    with (nullcontext(session) if session is not None else SessionLocal()) as db:
        for spec in targets:
            path = spec.full_path
            prefix = path.rstrip("/") + "/"
            stmt = select(real_path().label("full_path"), Cache.fid, Cache.pick_code, Cache.size).where(
                Cache.account_id == account_id, Cache.is_dir.is_(False),
            )
            parent_fid = None
            if not spec.recursive:
                parent_fid = db.scalar(select(Cache.fid).where(
                    Cache.account_id == account_id, match_paths(db, [path]), Cache.is_dir.is_(True),
                ))
            if parent_fid:
                stmt = stmt.where(Cache.parent_fid == parent_fid)
            else:
                # SQLite LIKE 默认忽略大小写，显式范围才能使用 (account_id, full_path) 索引。
                if db.get_bind().dialect.name == "sqlite":
                    stmt = stmt.where(Cache.full_path >= prefix, Cache.full_path < prefix[:-1] + "0")
                else:
                    stmt = stmt.where(real_path().like(_escape_like(prefix) + "%", escape="\\"))
                if not spec.recursive:
                    stmt = stmt.where(~real_path().like(_escape_like(prefix) + "%/%", escape="\\"))
            # LIMIT 也约束会预取整个结果集的驱动。达到阈值即丢弃局部快照，绝不据此删文件。
            remaining = SNAPSHOT_LIMIT - len(result)
            for i, (full, fid, pc, size) in enumerate(db.execute(stmt.limit(remaining)), 1):
                if i >= remaining:
                    return LARGE
                if not full.startswith(prefix) or (not spec.recursive and posixpath.dirname(full) != path):
                    continue
                if not is_path_excluded(full, spec.excluded_subtrees):
                    result[full] = (fid or "", pc or "", int(size or 0))
    return result


def _output_keys(account_id, before, after):
    from app.services import dl302_strm as strm
    from app.services.dl302_strm_parts.ownership import Ownership
    from app.services.dl302_strm_parts.prune_safety import canonical

    with SessionLocal() as db:
        account = db.get(DriveAccount, account_id) if account_id else None
        if account is not None:
            config = strm.load_effective_strm_config(db, create_if_missing=False)
            owners = Ownership(db, config, account)

        def project(paths, deleting):
            keys = {}
            for path in paths:
                if account is None:
                    if strm._is_allowed_media_file_path(path):
                        keys[path] = canonical(strm._media_path_to_strm_relative_path(path))
                else:
                    entry = owners.project(account, path, deleting=deleting)
                    if entry:
                        keys[path] = canonical(entry.rel)
            return keys

        return project(before, True), project(after, False)


def _scope_keys(keys, targets):
    from collections import defaultdict

    grouped = defaultdict(set)
    recursive = {t.full_path.rstrip("/") or "/" for t in targets if t.recursive}
    for path, key in keys.items():
        parent = posixpath.dirname(path)
        grouped[parent].add(key)
        # 递归刷新时把所有中间目录也纳入骤降统计，防止子目录 100→40 被同级大目录稀释。
        if recursive:
            cur = parent
            while cur not in ("", "/"):
                if cur in recursive or any(cur.startswith(r.rstrip("/") + "/") for r in recursive):
                    grouped[cur].add(key)
                nxt = posixpath.dirname(cur)
                if nxt == cur:
                    break
                cur = nxt
            if "/" in recursive:
                grouped["/"].add(key)
    return grouped


def changes(before, after, *, complete: bool, include_existing=False, account_id=None, targets=()):
    from app.services.dl302_strm_parts.prune_safety import cliff

    if before is LARGE or after is LARGE or max(len(before), len(after)) >= SNAPSHOT_LIMIT:
        return Changes(reason="streaming_rebuild")
    op = incremental_ops.IncrementalStrmOp
    result = Changes()
    rewrite = set()
    if before.keys() - after.keys():
        previous, current = _output_keys(account_id, before, after)
        old_scopes, new_scopes = _scope_keys(previous, targets), _scope_keys(current, targets)
        frozen = [p for p, keys in old_scopes.items() if cliff(len(keys), len(new_scopes[p]))]
        if not frozen and cliff(len(set(previous.values())), len(set(current.values()))):
            frozen = [t.full_path for t in targets] or list(old_scopes)
        if frozen:
            result = Changes(reason="output_cliff", review_paths=sorted(frozen))
            logger.warning("output_cliff account=%s STRM 输出骤降，已禁止删除，请复核目录 %s", account_id, frozen[:10])
        live = set(current.values())
        replaced = set()
        for path in sorted(before.keys() - after.keys()):
            key = previous.get(path)
            if key in live:
                replaced.add(key)
            elif complete and not frozen and key:
                result.append(op("delete", path, fid=before[path][0], recheck_cache=True))
        rewrite = {path for path, key in current.items() if key in replaced}
    for path, (fid, pc, size) in after.items():
        if include_existing or path in rewrite or before.get(path) != (fid, pc, size):
            result.append(op("upsert", path, fid=fid, pick_code=pc, file_size=size, recheck_cache=True))
    return result


def _current_ops(db, aid, collected, delta):
    """释放扫描锁或执行跨盘同步后，按路径复核最新缓存，避免旧快照覆盖后来的变更。"""
    op = incremental_ops.IncrementalStrmOp
    staged = {}
    for item in (collected or {}).get(aid, ()):
        staged[item.full_path] = item
        if len(staged) >= SNAPSHOT_LIMIT:
            return LARGE
    copied = delta.get("file_paths") or set()
    repair = set(delta.get("repair_paths") or ())
    if collected is None or aid not in collected:
        repair.update(delta.get("dir_paths") or ())
    if repair:
        from app.services.drive_account_lsdir_scan import TargetPathSpec

        cached = snapshot(aid, [TargetPathSpec(path, True) for path in sorted(repair)], session=db)
        if cached is LARGE:
            return LARGE
        # 失败范围可能与其他成功目标重叠。仅依据现存缓存补写，绝不推断缺失即删除。
        staged = {p: item for p, item in staged.items() if item.op != "delete" or not any(
            p.startswith(base.rstrip("/") + "/") for base in repair)}
        for path in cached:
            staged.setdefault(path, op("upsert", path))
    if len(staged) + len(copied) >= SNAPSHOT_LIMIT:
        return LARGE
    paths = sorted(staged.keys() | set(copied))
    ops = []
    for offset in range(0, len(paths), 300):
        chunk = paths[offset:offset + 300]
        # 只为即将提交的差集记录行标识和扫描时间，锁内再用新事务逐条比对。
        current = {row.full_path: row for row in db.execute(
            select(real_path().label("full_path"), Cache.fid, Cache.pick_code, Cache.size, Cache.is_dir, Cache.id, Cache.scanned_at)
            .where(Cache.account_id == aid, match_paths(db, chunk))
        )}
        for path in chunk:
            row = current.get(path)
            original = staged.get(path)
            if original and original.op == "upsert" and original.recheck_cache and not original.matches_cache(row):
                # 不能把旧改名的目标换成新文件，或丢掉目标只留下源删除。
                return STALE
            if row is not None:
                if not row.is_dir:
                    ops.append(op.from_cache(row))
            elif path in copied:
                ops.append(op("upsert", path, recheck_cache=True))
            elif staged[path].op == "delete":
                ops.append(op("delete", path, fid=staged[path].fid, recheck_cache=True))
    ops.sort(key=lambda item: item.op != "delete")
    return ops


def apply_targeted_strm(db, *, delta_by_account, trigger: str, collected=None) -> dict[str, Any]:
    """一个批次每个账号只调用一次。同步复制的目标文件和预刷差集合并去重。"""
    from app.services.backup_restore_parts.generational_state import assert_external_writes_enabled
    from app.services.drive_account_roles import get_account_role, is_non_ingest_role
    from app.services.dl302_strm import account_supports_strm_302

    assert_external_writes_enabled("STRM 增量更新")
    total = 0
    applied = False
    failure = None
    rebuild = False
    review = set()
    for aid, delta in delta_by_account.items():
        review.update(delta.get("review_paths") or ())
        if delta.get("streaming_paths"):
            rebuild = True
            continue
        try:
            with Session(bind=db.get_bind(), expire_on_commit=False) as account_db:
                account = account_db.get(DriveAccount, aid)
                if account is None or not account.enabled or account.runtime_status != "active":
                    continue
                if is_non_ingest_role(get_account_role(account)) or not account_supports_strm_302(account)[0]:
                    continue
                ops = _current_ops(account_db, aid, collected, delta)
                if ops is STALE:
                    failure = "stale_cache" if failure in (None, "strm_sync_running") else failure
                    continue
                if ops is LARGE:
                    rebuild = True
                    continue
                if not ops:
                    continue
                result = incremental_ops.apply_incremental_strm_ops(
                    account_db, account=account, ops=ops, trigger=trigger, own_transaction=True,
                    allow_delete=not delta.get("review_paths"),
                )
                account_db.commit()
        except Exception:
            logger.exception("定向 STRM 事务失败，安排禁删补写 account_id=%s", aid)
            rebuild = True
            failure = "incremental_failed" if failure in (None, "strm_sync_running") else failure
            continue
        if result.get("reason") in ("full_sync_in_progress", "strm_sync_running"):
            failure = failure or "strm_sync_running"
            continue
        if not result.get("ok") or result.get("needs_full_rebuild"):
            if failure in (None, "strm_sync_running", "stale_cache"):
                failure = result.get("reason") or "incremental_incomplete"
            continue
        applied |= bool(result.get("applied"))
        total += int(result.get("added", 0)) + int(result.get("updated", 0))
    catchup = {}
    if failure != "strm_sync_running" and (rebuild or failure):
        catchup["catchup_queued"] = _queue_catchup(catchup, f"{trigger}.bounded")
        if not catchup["catchup_queued"] and not failure:
            failure = "streaming_rebuild_not_scheduled"
    if review and not failure:
        return {"ok": False, "reason": "output_cliff", "review_paths": sorted(review), "prune_orphans": False,
                "generated_files": total, "message": "STRM 输出骤降，已保留原文件，请复核后再清理"}
    if failure:
        return {**catchup, "ok": False, "reason": failure, "review_paths": sorted(review),
                "prune_orphans": False, "retryable": True}
    if rebuild:
        return {"ok": True, "mode": "streaming_rebuild", "generated_files": total}
    return {"ok": True, "mode": "incremental", "generated_files": total, "skipped": not applied}


_PENDING = "strm.no_prune_catchup"


def _queue_catchup(result, source, *, legacy_trigger=None):
    """All requests rebuild the same global cache. Persist the newest generation before dispatch."""
    from uuid import uuid4
    from app.db.config_store import write_config_raw
    from app.services.drive_account_lsdir_scan import _schedule_full_scan_strm

    job_id = result.get("catchup_job_id") or uuid4().hex
    result.update(prune_orphans=False, retryable=True)
    try:
        with SessionLocal.begin() as db:
            write_config_raw(db, _PENDING, dict(job_id=job_id, prune_orphans=False))
        # The rebuild logs its own success with this exact 32-character trigger.
        result["catchup_job_id"] = job_id
        queued = _schedule_full_scan_strm(source=legacy_trigger or job_id, prune_orphans=False)
    except Exception:
        logger.exception("STRM 禁删补写未能入队 source=%s", source)
        return False
    result["retryable"] = not queued
    return queued


def log_rebuild_completion(db, result_payload, effective_mode, trigger, root_dir):
    try:
        from app.services import operation_logs

        operation_logs.write_operation_log(
            db,
            module="dl302_strm",
            action=f"rebuild:{effective_mode}",
            status="success" if result_payload["ok"] else "partial",
            trigger=trigger,
            target_type="strm",
            target_name=root_dir,
            summary=result_payload["message"],
            detail={
                "generated_files": result_payload["generated_files"],
                "added_files": result_payload["added_files"],
                "updated_files": result_payload["updated_files"],
                "removed_files": result_payload["removed_files"],
            },
        )
    except Exception as exc:
        logger.debug("记录 STRM 重建操作日志失败 trigger=%s err=%s", trigger, exc)


def recover_catchups():
    """Periodic replay. Never acknowledge a queued job or another generation's successful rebuild."""
    from sqlalchemy import update
    from app.db.config_store import read_config_raw
    from app.models.operation_log import OperationLog
    from app.models.system_config import SystemConfig
    from app.services.drive_account_lsdir_scan import _schedule_full_scan_strm

    try:
        with SessionLocal() as db:
            pending = read_config_raw(db, _PENDING, strict=True)
            if not pending:
                return False
            job_id = pending["job_id"]
            done = db.scalar(select(OperationLog.id).where(
                OperationLog.module == "dl302_strm", OperationLog.action.startswith("rebuild:"),
                OperationLog.trigger == job_id, OperationLog.status == "success").limit(1))
        if done:
            with SessionLocal.begin() as db:
                # Also serialize with enqueuers on SQLite where FOR UPDATE has no effect.
                condition = SystemConfig.config_key == _PENDING
                db.execute(update(SystemConfig).where(condition).values(updated_at=SystemConfig.updated_at))
                if read_config_raw(db, _PENDING, strict=True) == pending:
                    db.delete(db.scalar(select(SystemConfig).where(condition)))
            return False
        return _schedule_full_scan_strm(source=job_id, prune_orphans=False)
    except Exception:
        logger.exception("STRM 补写恢复失败，保留待重试记录")
        return False


def schedule_busy_retry(result, source):
    # Standalone scan consumers retain their source tag. Recovery always uses a
    # unique generation, so an earlier scan with that tag cannot clear new work.
    trigger = None if result.get("catchup_job_id") else f"{source}.strm_busy_fallback"
    return _queue_catchup(result, source, legacy_trigger=trigger)


def dispatch(account_id, targets, ops, source):
    reason = getattr(ops, "reason", "")
    if not ops and not reason:
        return
    try:
        paths = sorted({spec.full_path for spec in targets})
        with SessionLocal() as db:
            delta = {"dir_paths": paths, "review_paths": getattr(ops, "review_paths", ()),
                     "streaming_paths": paths if reason == "streaming_rebuild" else ()}
            result = apply_targeted_strm(db, delta_by_account={account_id: delta},
                                         collected={account_id: ops}, trigger=source)
        if result.get("reason") == "strm_sync_running":
            schedule_busy_retry(result, source)
        elif not result["ok"]:
            logger.warning("定向 STRM 更新未完成 account_id=%s result=%s", account_id, result)
        return result
    except Exception:
        logger.exception("定向 STRM 更新失败 account_id=%s source=%s", account_id, source)
