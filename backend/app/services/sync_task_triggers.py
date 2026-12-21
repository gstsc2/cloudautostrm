from __future__ import annotations

import logging
import re
import threading
from typing import Any, Callable

from sqlalchemy import select, func

from app.db.session import SessionLocal
from app.extensions.runtime.sync_executor import SyncExecutor
from app.extensions.runtime.execution_log import ExecutionLog
from app.models.sync_execution import SyncExecution
from app.models.sync_task import SyncTask
from app.models.sync_task_drama_link import SyncTaskDramaLink
from app.services import audit
from app.services.background_jobs import background_job_manager


logger = logging.getLogger(__name__)

# v3.5.0 止血：同步任务忙时合并登记 1 次补跑，避免丢掉尾随新入库文件又不堆叠 N 次并发
_COALESCE_LOCK = threading.Lock()
_PENDING_RERUN_UIDS: dict[str, str] = {}  # sync_task_uid -> base_source
_ACTIVE_SYNC_UIDS: set[str] = set()  # 进程内运行中集合，闭合查运行态与 finally 补跑的 TOCTOU 窗口


def _strip_coalesced_prefix(source: str | None) -> str:
    raw = str(source or "").strip()
    while raw.startswith("coalesced:"):
        raw = raw[len("coalesced:"):].strip()
    return raw or "auto"


def mark_sync_task_pending_rerun(sync_task_uid: str, *, source: str) -> bool:
    """当同步任务正在运行被跳过时，合并登记 1 次补跑请求；已登记则幂等合并返回 False。"""
    uid = str(sync_task_uid or "").strip()
    if not uid:
        return False
    base_src = _strip_coalesced_prefix(source)
    with _COALESCE_LOCK:
        if uid in _PENDING_RERUN_UIDS:
            return False
        _PENDING_RERUN_UIDS[uid] = base_src
        return True


def pop_pending_rerun_source(sync_task_uid: str) -> str | None:
    uid = str(sync_task_uid or "").strip()
    if not uid:
        return None
    with _COALESCE_LOCK:
        return _PENDING_RERUN_UIDS.pop(uid, None)


def list_pending_rerun_uids() -> list[str]:
    with _COALESCE_LOCK:
        return list(_PENDING_RERUN_UIDS.keys())


def clear_pending_reruns() -> None:
    with _COALESCE_LOCK:
        _PENDING_RERUN_UIDS.clear()
        _ACTIVE_SYNC_UIDS.clear()


def _schedule_coalesced_followup(sync_task_uid: str, *, _already_popped_source: str | None = None) -> bool:
    """当前轮次真正执行完毕后若存在合并登记的补跑，投递且仅投递 1 次后台补跑（禁递归叠加 coalesced: 前缀）。"""
    pending_src = _already_popped_source if _already_popped_source is not None else pop_pending_rerun_source(sync_task_uid)
    if pending_src is None:
        return False
    base_src = _strip_coalesced_prefix(pending_src)
    trigger_sync_tasks_by_sync_uids([sync_task_uid], source=f"coalesced:{base_src}")
    return True


def _try_acquire_sync_execution(sync_task_uid: str, *, db_running: bool, source: str) -> bool:
    """原子检查并占坑运行态：若正在运行则登记 1 次补跑返回 False（skip 分支绝不进入 followup）。"""
    uid = str(sync_task_uid or "").strip()
    base_src = _strip_coalesced_prefix(source)
    with _COALESCE_LOCK:
        if db_running or uid in _ACTIVE_SYNC_UIDS:
            if uid and uid not in _PENDING_RERUN_UIDS:
                _PENDING_RERUN_UIDS[uid] = base_src
            return False
        if uid:
            _ACTIVE_SYNC_UIDS.add(uid)
        return True


def _finish_sync_execution_and_followup(sync_task_uid: str, *, executed: bool) -> bool:
    """仅由真正执行过任务体的调用方在收尾释放运行态并原子消费 1 次合并补跑，彻底杜绝自旋风暴与 TOCTOU 丢唤醒。"""
    if not executed:
        return False
    uid = str(sync_task_uid or "").strip()
    pending_src: str | None = None
    with _COALESCE_LOCK:
        _ACTIVE_SYNC_UIDS.discard(uid)
        if uid:
            pending_src = _PENDING_RERUN_UIDS.pop(uid, None)
    if pending_src is None:
        return False
    return _schedule_coalesced_followup(uid, _already_popped_source=pending_src)


def shutdown_sync_trigger_executor(*, wait: bool = False) -> None:
    """兼容停机垫片（已归口 BackgroundJobManager）。"""
    _ = wait
    return None


def trigger_linked_sync_tasks_async(task_uids: list[str], *, source: str) -> None:
    uids = _normalize_task_uids(task_uids)
    if not uids:
        return
    if logger.isEnabledFor(logging.DEBUG):
        logger.debug(
            "submit linked sync tasks source=%s drama_task_uids=%s",
            str(source or ""),
            uids[:20],
        )
    src = str(source or "")
    background_job_manager.submit(
        "sync_trigger",
        lambda _ctx: _run_linked_sync_tasks(uids, src),
        name=f"联动同步:{src[:40] or 'auto'}",
        max_concurrency=1,
        stoppable=False,
    )


def should_trigger_linked_sync_for_drama_execution(execution: object | None) -> bool:
    if execution is None:
        return False
    status = str(getattr(execution, "status", "") or "").strip().lower()
    if status == "partial":
        return bool(getattr(execution, "_has_new_files", False))
    if status != "success":
        return False
    # 多链接模式下 tree_summary 是各链接树的合并文本，只要任一链接无新文件就包含
    # “无可转存文件”，文本启发式会误判。优先使用基于 transfer_count 的权威标志。
    has_new = getattr(execution, "_has_new_files", None)
    if has_new is not None:
        return bool(has_new)
    tree_summary = str(getattr(execution, "tree_summary", "") or "")
    if "无可转存文件" in tree_summary:
        return False
    run_log = str(getattr(execution, "run_log", "") or "")
    for m in re.finditer(r"saved_fids:\s*(\d+)", run_log):
        try:
            if int(m.group(1)) > 0:
                return True
        except Exception as _exc:
            logger.debug("handled exception at services/sync_task_triggers.py:59: %s", _exc)
            continue
    if " -> " in tree_summary:
        return True
    return False


def run_linked_sync_tasks_blocking(
    drama_task_uids: list[str],
    *,
    source: str,
    log: ExecutionLog | None = None,
    strategy_override_resolver: Callable[[SyncTask], dict[str, Any] | None] | None = None,
    sync_task_uids_override: list[str] | None = None,
) -> list[dict[str, object]]:
    uids = _normalize_task_uids(drama_task_uids)
    if not uids and not sync_task_uids_override:
        return []
    log = log or ExecutionLog()

    with SessionLocal() as db:
        if sync_task_uids_override:
            # Use provided sync_task_uids directly (e.g. from payload for preview/run-once)
            sync_uids = _normalize_task_uids(sync_task_uids_override)
        else:
            # For batch: compute min(sort_order) per sync_task_uid across all drama tasks,
            # then order by that min — this deduplicates and produces optimal ordering.
            rows = (
                db.execute(
                    select(
                        SyncTaskDramaLink.sync_task_uid,
                        func.min(SyncTaskDramaLink.sort_order).label("min_order"),
                    )
                    .where(SyncTaskDramaLink.task_uid.in_(uids))
                    .group_by(SyncTaskDramaLink.sync_task_uid)
                    .order_by(func.min(SyncTaskDramaLink.sort_order).asc())
                )
                .all()
            )
            sync_uids = [str(r[0]) for r in rows if str(r[0] or "").strip()]
        if not sync_uids:
            return []
        tasks = (
            db.execute(select(SyncTask).where(SyncTask.uid.in_(sync_uids), SyncTask.enabled.is_(True)))
            .scalars()
            .all()
        )
        if not tasks:
            return []
        # Sort tasks by the order defined in sync_uids
        uid_order = {uid: idx for idx, uid in enumerate(sync_uids)}
        tasks = sorted(tasks, key=lambda t: uid_order.get(str(getattr(t, 'uid', '') or ''), 999999))

    results: list[dict[str, object]] = []
    log.section("关联同步任务（阻塞）")
    log.line(f"来源: {str(source or '').strip()}")
    log.line(f"追剧任务数: {len(uids)}")
    log.line(f"同步任务数: {len(tasks)}")

    for task in tasks:
        sync_task_id = int(getattr(task, "id", 0) or 0)
        sync_task_uid = str(getattr(task, "uid", "") or "").strip()
        sync_task_name = str(getattr(task, "name", "") or "").strip()
        target_type = str(getattr(task, "target_type", "") or "").strip().lower()
        target_account_id = int(getattr(task, "target_account_id", 0) or 0) or None
        target_path = str(getattr(task, "target_path", "") or "").strip()

        # Short session: check running status and load task
        row = None
        with SessionLocal() as tdb:
            running = (
                tdb.execute(
                    select(SyncExecution.id).where(
                        SyncExecution.sync_task_id == int(sync_task_id),
                        SyncExecution.status == "running",
                        SyncExecution.finished_at.is_(None),
                    )
                )
                .scalars()
                .first()
            )
            if not _try_acquire_sync_execution(sync_task_uid, db_running=(running is not None), source=source):
                log.line(f"跳过: {sync_task_name}（正在运行，已合并登记 1 次补跑 execution_id={int(running) if running is not None else 'active'}）")
                results.append(
                    {
                        "sync_task_id": sync_task_id,
                        "uid": sync_task_uid,
                        "name": sync_task_name,
                        "status": "skipped",
                        "execution_id": int(running) if running is not None else None,
                        "target_type": target_type,
                        "target_account_id": target_account_id,
                        "target_path": target_path,
                        "message": "running",
                    }
                )
                continue
            row = tdb.get(SyncTask, int(sync_task_id))
            if row is None:
                _finish_sync_execution_and_followup(sync_task_uid, executed=True)
                log.line(f"跳过: {sync_task_name}（任务不存在）")
                results.append(
                    {
                        "sync_task_id": sync_task_id,
                        "uid": sync_task_uid,
                        "name": sync_task_name,
                        "status": "skipped",
                        "execution_id": None,
                        "target_type": target_type,
                        "target_account_id": target_account_id,
                        "target_path": target_path,
                        "message": "not_found",
                    }
                )
                continue
            # Compute strategy override while session is open
            strategy_override = None
            if strategy_override_resolver is not None:
                strategy_override = strategy_override_resolver(row)
                if not isinstance(strategy_override, dict) or not strategy_override:
                    strategy_override = None
            # Expunge row from session so it can be used after session closes
            tdb.expunge(row)

        # Session closed — execute sync task (potentially long-running)
        force_refresh_suppressed = bool(strategy_override and strategy_override.get("force_refresh") is False)
        if force_refresh_suppressed:
            log.line(f"联动覆盖: {sync_task_name} force_refresh=false")
        try:
            execution = SyncExecutor(db=None).run_sync_task(
                row,
                log=log,
                strategy_override=strategy_override,
                audit_actor=audit.LINKED_ACTOR,
                audit_source=audit.SOURCE_LINKED,
            )
            execution_id = int(getattr(execution, "id", 0) or 0) or None
            status = str(getattr(execution, "status", "") or "").strip() or "unknown"
            message = str(getattr(execution, "message", "") or "").strip()
            log.line(f"完成: {sync_task_name} status={status}")
            results.append(
                {
                    "sync_task_id": sync_task_id,
                    "uid": sync_task_uid,
                    "name": sync_task_name,
                    "status": status,
                    "execution_id": execution_id,
                    "target_type": target_type,
                    "target_account_id": target_account_id,
                    "target_path": target_path,
                    "message": message,
                    "force_refresh_suppressed": force_refresh_suppressed,
                }
            )
        except Exception as exc:
            message = str(getattr(exc, "message", None) or str(exc) or type(exc).__name__).strip()
            log.line(f"失败: {sync_task_name} err={message}")
            results.append(
                {
                    "sync_task_id": sync_task_id,
                    "uid": sync_task_uid,
                    "name": sync_task_name,
                    "status": "failed",
                    "execution_id": None,
                    "target_type": target_type,
                    "target_account_id": target_account_id,
                    "target_path": target_path,
                    "message": message,
                    "force_refresh_suppressed": False,
                }
            )
        finally:
            _finish_sync_execution_and_followup(sync_task_uid, executed=True)
    return results


def _normalize_task_uids(values: list[str] | None) -> list[str]:
    if not values:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for raw in values:
        uid = str(raw or "").strip()
        if not uid or uid in seen:
            continue
        seen.add(uid)
        out.append(uid)
    return out


def _run_linked_sync_tasks(task_uids: list[str], source: str) -> None:
    try:
        with SessionLocal() as db:
            rows = (
                db.execute(
                    select(
                        SyncTaskDramaLink.sync_task_uid,
                        func.min(SyncTaskDramaLink.sort_order).label("min_order"),
                    )
                    .where(SyncTaskDramaLink.task_uid.in_(task_uids))
                    .group_by(SyncTaskDramaLink.sync_task_uid)
                    .order_by(func.min(SyncTaskDramaLink.sort_order).asc())
                )
                .all()
            )
            sync_uids = [str(r[0]) for r in rows if str(r[0] or "").strip()]
            if not sync_uids:
                return

            tasks = (
                db.execute(
                    select(SyncTask.id, SyncTask.uid, SyncTask.name)
                    .where(SyncTask.uid.in_(sync_uids), SyncTask.enabled.is_(True))
                )
                .all()
            )
            if not tasks:
                return
            # Sort tasks by the order defined in sync_uids
            uid_order = {uid: idx for idx, uid in enumerate(sync_uids)}
            tasks = sorted(tasks, key=lambda t: uid_order.get(str(t[1] or ''), 999999))

        logger.info("触发关联同步任务 source=%s drama_tasks=%s sync_tasks=%s", source, len(task_uids), len(tasks))
        skipped = 0
        failed = 0
        success = 0

        for task_id, task_uid, task_name in tasks:
            # P1-3 (M-16): 短会话检重并取出脱管 task 后立即释放连接，严禁持 DB 连接跨越整轮同步任务
            task = None
            executed = False
            with SessionLocal() as tdb:
                running = (
                    tdb.execute(
                        select(SyncExecution.id).where(
                            SyncExecution.sync_task_id == int(task_id),
                            SyncExecution.status == "running",
                            SyncExecution.finished_at.is_(None),
                        )
                    )
                    .scalars()
                    .first()
                )
                if not _try_acquire_sync_execution(task_uid, db_running=(running is not None), source=source):
                    skipped += 1
                    logger.info(
                        "跳过同步任务：正在运行（已合并登记 1 次补跑） sync_task_id=%s uid=%s name=%s running_execution_id=%s",
                        task_id,
                        task_uid,
                        task_name,
                        running,
                    )
                    continue
                task = tdb.get(SyncTask, int(task_id))
                if task is None:
                    _finish_sync_execution_and_followup(task_uid, executed=True)
                    skipped += 1
                    continue
                tdb.expunge(task)
            executed = True
            try:
                execution = SyncExecutor(db=None).run_sync_task(
                    task,
                    audit_actor=audit.LINKED_ACTOR,
                    audit_source=audit.SOURCE_LINKED,
                )
                success += 1
            except Exception as e:
                failed += 1
                logger.warning(
                    "同步任务执行失败 sync_task_id=%s uid=%s name=%s err=%s",
                    task_id,
                    task_uid,
                    task_name,
                    str(e).strip() or type(e).__name__,
                )
            finally:
                _finish_sync_execution_and_followup(task_uid, executed=executed)

        logger.info(
            "关联同步任务触发完成 source=%s drama_tasks=%s sync_tasks=%s success=%s skipped=%s failed=%s",
            source,
            len(task_uids),
            len(tasks),
            success,
            skipped,
            failed,
        )
    except Exception as e:
        logger.exception("关联同步任务触发异常 source=%s err=%s", source, str(e).strip() or type(e).__name__)


def trigger_sync_tasks_by_sync_uids(sync_task_uids: list[str], *, source: str) -> None:
    """直接按同步任务 uid 触发同步任务，不依赖 SyncTaskDramaLink 关联表。"""
    if not sync_task_uids:
        return
    uids = list(sync_task_uids)
    src = str(source or "")
    background_job_manager.submit(
        "sync_trigger",
        lambda _ctx: _run_sync_tasks_by_uids(uids, src),
        name=f"直推同步:{src[:40] or 'auto'}",
        max_concurrency=1,
        stoppable=False,
    )


def _run_sync_tasks_by_uids(sync_uids: list[str], source: str) -> None:
    try:
        with SessionLocal() as db:
            tasks = (
                db.execute(
                    select(SyncTask.id, SyncTask.uid, SyncTask.name)
                    .where(SyncTask.uid.in_(sync_uids), SyncTask.enabled.is_(True))
                )
                .all()
            )
            if not tasks:
                return
            # Sort tasks by the order defined in sync_uids
            uid_order = {uid: idx for idx, uid in enumerate(sync_uids)}
            tasks = sorted(tasks, key=lambda t: uid_order.get(str(t[1] or ''), 999999))

        logger.info("直接触发同步任务 source=%s sync_tasks=%s", source, len(tasks))
        for task_id, task_uid, task_name in tasks:
            task = None
            executed = False
            with SessionLocal() as tdb:
                running = (
                    tdb.execute(
                        select(SyncExecution.id).where(
                            SyncExecution.sync_task_id == int(task_id),
                            SyncExecution.status == "running",
                            SyncExecution.finished_at.is_(None),
                        )
                    )
                    .scalars()
                    .first()
                )
                if not _try_acquire_sync_execution(task_uid, db_running=(running is not None), source=source):
                    logger.info("跳过同步任务（正在运行，已合并登记 1 次补跑） uid=%s name=%s", task_uid, task_name)
                    continue
                task = tdb.get(SyncTask, int(task_id))
                if task is None:
                    _finish_sync_execution_and_followup(task_uid, executed=True)
                    continue
                tdb.expunge(task)
            executed = True
            try:
                execution = SyncExecutor(db=None).run_sync_task(
                    task,
                    audit_actor=audit.LINKED_ACTOR,
                    audit_source=audit.SOURCE_LINKED,
                )
                logger.info(
                    "同步任务执行完成 uid=%s status=%s",
                    task_uid,
                    str(getattr(execution, "status", "") or ""),
                )
            except Exception as e:
                logger.warning("同步任务执行失败 uid=%s name=%s err=%s", task_uid, task_name, str(e).strip() or type(e).__name__)
            finally:
                _finish_sync_execution_and_followup(task_uid, executed=executed)
    except Exception as e:
        logger.exception("直接触发同步任务异常 sync_uids=%s source=%s err=%s", sync_uids, source, str(e).strip() or type(e).__name__)
