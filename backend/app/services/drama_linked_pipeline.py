from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.session import SessionLocal
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.extensions.runtime.execution_log import ExecutionLog
from app.models.drive_account import DriveAccount
from app.models.sync_execution_file import SyncExecutionFile
from app.services.dl302_cas import submit_dl302_cas_task_delta
from app.services.dl302_settings import extract_dl302_cas_base_paths
from app.services.dl302_strm_parts.targeted import apply_targeted_strm, schedule_busy_retry
from app.services.drive_account_lsdir_scan import refresh_drive_account_lsdir_paths, scan_is_complete
from app.services.drive_accounts import account_sort_key
from app.services.sync_task_triggers import run_linked_sync_tasks_blocking


logger = logging.getLogger(__name__)

from app.services.media_parser.types import VIDEO_EXTS_WITH_CAS as _MP_VIDEO_EXTS_WITH_CAS

_CAS_VIDEO_EXTS = _MP_VIDEO_EXTS_WITH_CAS | frozenset({".zip"})


def _norm_abs_path(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if not text.startswith("/"):
        text = "/" + text.lstrip("/")
    normalized = str(PurePosixPath(text))
    return normalized if normalized.startswith("/") else "/" + normalized.lstrip("/")


def _join_path(base: str, rel: str) -> str:
    b = _norm_abs_path(base)
    r = str(rel or "").strip().strip("/")
    if not b:
        return ""
    if not r:
        return b
    return str(PurePosixPath(b) / r)


def _is_within_base(base: str, path: str) -> bool:
    b = _norm_abs_path(base)
    p = _norm_abs_path(path)
    if not b or not p:
        return False
    if b == "/":
        return True
    return p == b or p.startswith(b + "/")


def _pick_cas_base_path(account: DriveAccount | None, target_path: str) -> str:
    normalized_target = _norm_abs_path(target_path)
    if account is None:
        return normalized_target
    configured: list[str] = []
    for raw in extract_dl302_cas_base_paths(account):
        normalized = _norm_abs_path(raw)
        if normalized and normalized not in configured:
            configured.append(normalized)
    for base_path in configured:
        if _is_within_base(base_path, normalized_target):
            return base_path
    return configured[0] if configured else normalized_target


def _is_cas_video_path(path: str) -> bool:
    suffix = str(PurePosixPath(str(path or "")).suffix or "").lower()
    return suffix in _CAS_VIDEO_EXTS


def _normalize_drive_type_key(raw: Any) -> str:
    dt = str(raw or "").strip().lower()
    if dt == "189":
        return "cloud189"
    return dt


def resolve_drama_linked_account_id(
    db: Session,
    *,
    task: Any,
    execution: Any,
) -> int | None:
    """统一解析追剧后置联动目标账号 ID（runtime_account_id → 账号名按盘型/退化查表 → 网盘默认启用账号回退）。"""
    task_data = getattr(execution, "_runtime_task_data", None)
    if not isinstance(task_data, dict):
        task_data = {}
    adapter = getattr(execution, "_runtime_adapter", None)

    raw_runtime_id = task_data.get("_runtime_account_id")
    if raw_runtime_id is not None and not isinstance(raw_runtime_id, bool):
        try:
            aid = int(raw_runtime_id)
            if aid > 0 and db.get(DriveAccount, aid) is not None:
                return aid
        except (TypeError, ValueError) as exc:
            logger.debug("resolve_drama_linked_account_id ignore invalid runtime_account_id=%r: %s", raw_runtime_id, exc)

    resolved_drive_type = (
        _normalize_drive_type_key(task_data.get("_runtime_drive_type"))
        or _normalize_drive_type_key(getattr(adapter, "DRIVE_TYPE", None))
    )
    if not resolved_drive_type:
        shareurl = str(getattr(task, "shareurl", "") or task_data.get("shareurl") or "").strip()
        if shareurl:
            try:
                resolved_drive_type = _normalize_drive_type_key(AdapterRegistry.detect_drive_type(shareurl))
            except Exception as exc:
                logger.debug("resolve_drama_linked_account_id detect_drive_type skipped: %s", exc)

    resolved_account_name = (
        str(task_data.get("_runtime_account_name") or "").strip()
        or str(getattr(task, "account_name", "") or "").strip()
        or str(getattr(adapter, "account_name", "") or "").strip()
    )
    if resolved_account_name:
        if resolved_drive_type:
            exact_id = (
                db.execute(
                    select(DriveAccount.id).where(
                        DriveAccount.name == resolved_account_name,
                        DriveAccount.drive_type == resolved_drive_type,
                    )
                )
                .scalars()
                .first()
            )
            if exact_id:
                return int(exact_id)
        fallback_name_id = (
            db.execute(select(DriveAccount.id).where(DriveAccount.name == resolved_account_name))
            .scalars()
            .first()
        )
        if fallback_name_id:
            return int(fallback_name_id)

    if resolved_drive_type:
        enabled_rows = (
            db.execute(
                select(DriveAccount).where(
                    DriveAccount.drive_type == resolved_drive_type,
                    DriveAccount.enabled.is_(True),
                )
            )
            .scalars()
            .all()
        )
        if enabled_rows:
            enabled_rows.sort(key=account_sort_key)
            chosen_id = int(getattr(enabled_rows[0], "id", 0) or 0)
            if chosen_id > 0:
                return chosen_id
    return None


@dataclass(slots=True)
class DramaLinkedBatchItem:
    task_uid: str
    task_id: int | None
    account_id: int
    savepath: str
    changed_relative_dirs: list[str] | None = None


@dataclass(frozen=True, slots=True)
class DramaPreRefreshContext:
    account_id: int
    savepath: str
    strm_ops: tuple = ()
    strm_reason: str = ""
    review_paths: tuple = ()


def _normalize_batch_items(items: list[DramaLinkedBatchItem] | None) -> list[DramaLinkedBatchItem]:
    normalized: list[DramaLinkedBatchItem] = []
    seen: set[str] = set()
    for item in items or []:
        uid = str(getattr(item, "task_uid", "") or "").strip()
        account_id = int(getattr(item, "account_id", 0) or 0)
        savepath = _norm_abs_path(str(getattr(item, "savepath", "") or ""))
        if not uid or account_id <= 0 or not savepath:
            continue
        if uid in seen:
            continue
        seen.add(uid)
        raw_changed = getattr(item, "changed_relative_dirs", None)
        changed_relative_dirs = [str(x or "").strip() for x in (raw_changed or []) if str(x or "").strip()]
        normalized.append(
            DramaLinkedBatchItem(
                task_uid=uid,
                task_id=int(getattr(item, "task_id", 0) or 0) or None,
                account_id=account_id,
                savepath=savepath,
                changed_relative_dirs=changed_relative_dirs or None,
            )
        )
    return normalized


def _normalize_relative_dir(value: str) -> str:
    text = str(value or "").strip().strip("/")
    if not text:
        return ""
    normalized = str(PurePosixPath(text)).strip().strip("/")
    if normalized in {"", "."}:
        return ""
    return normalized


def _collect_pre_refresh_requests(items: list[DramaLinkedBatchItem]) -> list[tuple[int, str, list[str] | None]]:
    grouped: dict[tuple[int, str], set[str]] = {}
    for item in items:
        key = (int(item.account_id), _norm_abs_path(item.savepath))
        rel_dirs = grouped.setdefault(key, set())
        for raw in item.changed_relative_dirs or []:
            normalized = _normalize_relative_dir(raw)
            if normalized:
                rel_dirs.add(normalized)
    requests: list[tuple[int, str, list[str] | None]] = []
    for (account_id, savepath), rel_dirs in sorted(grouped.items(), key=lambda it: (it[0][0], it[0][1])):
        requests.append((account_id, savepath, sorted(rel_dirs) if rel_dirs else None))
    return requests


def _run_pre_sync_lsdir_refresh_stage(
    *,
    items: list[DramaLinkedBatchItem],
    source: str,
    log: ExecutionLog,
) -> list[DramaPreRefreshContext]:
    log.set_stage("linked_pre_refresh_lsdir")
    log.section("前置刷新 lsdir 缓存")
    requests = _collect_pre_refresh_requests(items)
    if not requests:
        log.line("跳过: 无有效追剧保存目录")
        return []

    successful: list[DramaPreRefreshContext] = []
    for account_id, savepath, relative_dir_paths in requests:
        try:
            ops = []
            stats = refresh_drive_account_lsdir_paths(
                account_id=int(account_id),
                savepath=str(savepath),
                relative_dir_paths=relative_dir_paths,
                recursive_savepath=False,
                source=f"{source}.pre_sync",
                wait_if_busy=True,
                max_wait_seconds=600.0,
                include_cas_root_dir=False,
                trigger_strm=False,
                collect_strm_ops=ops,
            )
            if not scan_is_complete(stats):
                log.line(f"WARN: 前置刷新未完成，收尾时按现有缓存补写并禁止删除 {savepath}")
                continue
            successful.append(DramaPreRefreshContext(
                int(account_id), str(savepath), tuple(ops),
                getattr(stats, "strm_reason", ""), getattr(stats, "strm_review_paths", ()),
            ))
            try:
                from app.services.cas_automation import enqueue_cas_auto_paths

                cas_dirs = [
                    f"{str(savepath).rstrip('/')}/{str(rd).strip('/')}" if str(rd).strip("/") else str(savepath)
                    for rd in (relative_dir_paths or [""])
                ]
                enqueue_cas_auto_paths(int(account_id), dir_paths=cas_dirs, source=f"{source}.drama")
            except Exception as cas_exc:
                logger.debug("追剧后投递 CAS 自动化防抖队列失败 account_id=%s err=%s", account_id, cas_exc)
            log.line(
                "OK: "
                f"account_id={int(account_id)} savepath={savepath} "
                f"touched_dirs={len(relative_dir_paths or [])} "
                f"scanned_dirs={int(getattr(stats, 'scanned_dirs', 0) or 0)} "
                f"cached_items={int(getattr(stats, 'cached_items', 0) or 0)}"
            )
        except Exception as exc:
            msg = str(getattr(exc, "message", None) or str(exc) or type(exc).__name__).strip()
            log.line(
                "WARN: "
                f"account_id={int(account_id)} savepath={savepath} "
                f"前置刷新失败 err={msg}"
            )
    return successful


def _build_linked_sync_strategy_override(
    task: object,
    *,
    successful_pre_refreshes: list[DramaPreRefreshContext],
) -> dict[str, Any] | None:
    if not successful_pre_refreshes:
        return None
    endpoint_candidates = (
        (
            str(getattr(task, "source_type", "") or "").strip().lower(),
            int(getattr(task, "source_account_id", 0) or 0),
            _norm_abs_path(str(getattr(task, "source_path", "") or "")),
        ),
        (
            str(getattr(task, "target_type", "") or "").strip().lower(),
            int(getattr(task, "target_account_id", 0) or 0),
            _norm_abs_path(str(getattr(task, "target_path", "") or "")),
        ),
    )
    for endpoint_type, account_id, endpoint_path in endpoint_candidates:
        if endpoint_type != "netdisk" or account_id <= 0 or not endpoint_path:
            continue
        for ctx in successful_pre_refreshes:
            if int(ctx.account_id) != int(account_id):
                continue
            if _is_within_base(ctx.savepath, endpoint_path):
                return {"force_refresh": False}
    return None


def _load_drive_accounts(account_ids: set[int]) -> dict[int, DriveAccount]:
    normalized_ids = sorted({int(x) for x in account_ids if int(x or 0) > 0})
    if not normalized_ids:
        return {}
    with SessionLocal() as db:
        rows = db.execute(select(DriveAccount).where(DriveAccount.id.in_(normalized_ids))).scalars().all()
    return {int(getattr(row, "id", 0) or 0): row for row in rows if int(getattr(row, "id", 0) or 0) > 0}


def _build_linked_stage_context(
    *,
    items: list[DramaLinkedBatchItem],
    sync_results: list[dict[str, object]],
) -> tuple[dict[int, dict[str, set[str]]], dict[int, str], dict[int, str]]:
    delta_by_account: dict[int, dict[str, set[str]]] = {}
    account_base_path: dict[int, str] = {}
    account_ids = {int(item.account_id) for item in items}
    account_ids.update(int(item.get("target_account_id") or 0) for item in sync_results if int(item.get("target_account_id") or 0) > 0)
    accounts_by_id = _load_drive_accounts(account_ids)
    cas_base_path_by_account: dict[int, str] = {}

    for item in items:
        account_id = int(item.account_id)
        base_path = _norm_abs_path(item.savepath)
        account_base_path.setdefault(account_id, base_path)
        account = accounts_by_id.get(account_id)
        cas_base_path_by_account.setdefault(
            account_id,
            _pick_cas_base_path(account, base_path),
        )
        changed_dirs = set()
        for rel in item.changed_relative_dirs or []:
            changed_dirs.add(_join_path(base_path, rel))
        if not changed_dirs:
            changed_dirs.add(base_path)
        delta_by_account.setdefault(account_id, {"dir_paths": set(), "file_paths": set()})["dir_paths"].update(changed_dirs)

    for item in sync_results:
        if str(item.get("status") or "").strip().lower() != "success":
            continue
        if str(item.get("target_type") or "").strip().lower() != "netdisk":
            continue
        execution_id = int(item.get("execution_id") or 0) or 0
        account_id = int(item.get("target_account_id") or 0) or 0
        base_path = _norm_abs_path(str(item.get("target_path") or ""))
        if execution_id <= 0 or account_id <= 0 or not base_path:
            continue
        account_base_path.setdefault(account_id, base_path)
        account = accounts_by_id.get(account_id)
        cas_base_path_by_account.setdefault(
            account_id,
            _pick_cas_base_path(account, base_path),
        )
        with SessionLocal() as db:
            rows = (
                db.execute(
                    select(SyncExecutionFile.path).where(
                        SyncExecutionFile.sync_execution_id == int(execution_id),
                        SyncExecutionFile.action == "copy",
                        SyncExecutionFile.status.in_(["success", "skipped"]),
                    )
                )
                .scalars()
                .all()
            )
        payload = delta_by_account.setdefault(account_id, {"dir_paths": set(), "file_paths": set()})
        for raw_path in rows:
            full_path = _norm_abs_path(str(raw_path or ""))
            if not full_path:
                continue
            if not _is_within_base(base_path, full_path):
                continue
            if not _is_cas_video_path(full_path):
                continue
            payload["file_paths"].add(full_path)

    return delta_by_account, account_base_path, cas_base_path_by_account


def _enqueue_catchup(result, source):
    from uuid import uuid4
    from app.services.operation_logs import write_operation_log

    job_id = uuid4().hex
    result.update(catchup_queued=False, retryable=True, prune_orphans=False, catchup_job_id=job_id)
    queued = False
    try:
        queued = bool(schedule_busy_retry(result, f"{source}.{job_id}"))
    finally:
        receipt = write_operation_log(None, module="drama", action="strm_catchup",
                                      status="success" if queued else "failed", trigger="scheduler",
                                      target_type="strm_catchup", target_id=job_id,
                                      summary="STRM 补写已入队" if queued else "STRM 补写入队失败，可重试")
        if not receipt:
            result.pop("catchup_job_id", None)
    result.update(catchup_queued=bool(queued and receipt), retryable=not (queued and receipt))
    return result["catchup_queued"]


def run_cas_strm_stage(
    *,
    delta_by_account: dict[int, dict[str, set[str]]],
    account_base_path: dict[int, str],
    cas_base_path_by_account: dict[int, str],
    source: str,
    log: ExecutionLog,
    collected: dict[int, list] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    from app.services.cas_automation import enqueue_cas_auto_paths, load_cas_automation_config
    from app.services.dl302_settings import get_or_create_dl302_setting, load_dl302_config

    cas_tasks: list[dict[str, Any]] = []

    # 检查是否配置了 CAS 文件生成目录及 CAS 自动化开关，未配置则跳过 CAS 增量生成
    with SessionLocal() as db:
        setting = get_or_create_dl302_setting(db)
        pipeline_config = load_dl302_config(setting)
        cas_auto_cfg = load_cas_automation_config(db)
    cas_root_dir_configured = bool(str(pipeline_config.get("cas_root_dir") or "").strip())
    cas_auto_enabled = bool(cas_auto_cfg.get("enabled", False))

    log.set_stage("linked_cas_delta")
    log.section("增量 CAS 生成")
    if not cas_root_dir_configured:
        log.line("SKIP: 未配置 CAS 文件生成目录，跳过 CAS 增量生成")
    elif cas_auto_enabled:
        for account_id, payload in sorted(delta_by_account.items(), key=lambda it: it[0]):
            file_paths = sorted(payload.get("file_paths") or set())
            if file_paths:
                try:
                    enqueue_cas_auto_paths(int(account_id), file_paths=file_paths, source=f"{source}.sync")
                except Exception as cas_exc:
                    logger.debug("同步后投递 CAS 自动化防抖队列失败 account_id=%s err=%s", account_id, cas_exc)
        log.line("OK: 已统一通过 CAS 自动化防抖队列按护栏策略增量处理")
    else:
        for account_id, payload in sorted(delta_by_account.items(), key=lambda it: it[0]):
            dir_paths = sorted(payload.get("dir_paths") or set())
            file_paths = sorted(payload.get("file_paths") or set())
            with SessionLocal() as db:
                try:
                    task = submit_dl302_cas_task_delta(
                        int(account_id),
                        db,
                        base_path=cas_base_path_by_account.get(account_id),
                        dir_paths=dir_paths,
                        file_paths=file_paths,
                        fast_compute=True,
                    )
                    db.commit()
                    cas_tasks.append(task)
                    log.line(
                        f"OK: account_id={account_id} task_id={str(task.get('task_id') or '')} "
                        f"total={int(task.get('total_items') or 0)} skipped={int(task.get('skipped_items') or 0)}"
                    )
                except Exception as exc:
                    db.rollback()
                    msg = str(getattr(exc, "message", None) or str(exc) or type(exc).__name__).strip()
                    log.line(f"WARN: account_id={account_id} CAS 增量提交失败 err={msg}")

    log.set_stage("linked_strm_delta")
    log.section("增量 STRM 更新（本地）")
    strm_result: dict[str, Any] | None = None
    with SessionLocal() as db:
        try:
            strm_result = apply_targeted_strm(
                db, trigger=str(source or "linked_pipeline"), delta_by_account=delta_by_account, collected=collected,
            )
            if isinstance(strm_result, dict) and strm_result.get("ok") is False and str(strm_result.get("reason") or "") == "strm_sync_running":
                db.rollback()  # The scheduler and the receipt each open their own session.
                if _enqueue_catchup(strm_result, source):
                    log.line("INFO: STRM 锁忙，已安排禁删补写")
                else:
                    log.line("WARN: STRM 锁忙，禁删补写未能入队")
                if strm_result.get("review_paths"):
                    log.line(f"WARN: STRM 输出骤降，请复核目录 {strm_result['review_paths']}")
            elif not strm_result.get("ok"):
                log.line(f"WARN: 增量 STRM 更新未完成 {strm_result.get('reason')}")
            else:
                log.line(
                    f"OK: mode={str(strm_result.get('mode') if strm_result else '')} "
                    f"files={int(strm_result.get('generated_files') if strm_result else 0)}"
                )
        except Exception as exc:
            db.rollback()
            msg = str(getattr(exc, "message", None) or str(exc) or type(exc).__name__).strip()
            strm_result = {"ok": False, "reason": "incremental_failed", "retryable": True}
            log.line(f"WARN: 增量 STRM 更新失败 err={msg}")

    return cas_tasks, strm_result


def _has_linked_sync(db: Session, items: list[DramaLinkedBatchItem], override: list[str] | None) -> bool:
    """与 run_linked_sync_tasks_blocking 同口径，显式选择优先于已保存的关联。"""
    from app.models.sync_task import SyncTask
    from app.models.sync_task_drama_link import SyncTaskDramaLink

    query = select(SyncTask.id).where(SyncTask.enabled.is_(True))
    if override:
        query = query.where(SyncTask.uid.in_([uid.strip() for uid in override if uid]))
    else:
        query = query.join(SyncTaskDramaLink, SyncTaskDramaLink.sync_task_uid == SyncTask.uid).where(
            SyncTaskDramaLink.task_uid.in_([item.task_uid for item in items])
        )
    return db.scalar(query.limit(1)) is not None


def _emptied_sync_sources(sync_results: list[dict[str, object]]) -> set[tuple[int, str]]:
    """Verify delete_source_after_sync completed for every file in this source subtree."""
    from app.models.sync_execution import SyncExecution
    from app.models.sync_task import SyncTask

    ids = {row["execution_id"] for row in sync_results if row.get("status") == "success" and row.get("execution_id")}
    emptied: set[tuple[int, str]] = set()
    if not ids:
        return emptied
    with SessionLocal() as db:
        rows = db.execute(
            select(SyncTask.source_account_id, SyncTask.source_path, SyncExecution.stats_json)
            .join(SyncTask, SyncTask.id == SyncExecution.sync_task_id)
            .where(SyncExecution.id.in_(ids), SyncTask.source_type == "netdisk")
        )
        for account_id, path, raw in rows:
            try:
                stats = json.loads(raw or "{}")
                if not account_id or not path or not isinstance(stats, dict):
                    continue
                total = int(stats.get("total_files") or 0)
                if total > 0 and int(stats.get("source_deleted_files") or 0) == total:
                    emptied.add((account_id, _norm_abs_path(path)))
            except (TypeError, ValueError) as exc:
                logger.debug("Invalid linked sync statistics: %s", exc)
    return emptied


def run_drama_linked_batch_pipeline(
    *,
    items: list[DramaLinkedBatchItem],
    source: str,
    log: ExecutionLog | None = None,
    sync_task_uids: list[str] | None = None,
) -> dict[str, Any]:
    log = log or ExecutionLog()
    batch_items = _normalize_batch_items(items)
    if not batch_items:
        return {
            "ok": True,
            "drama_task_uids": [],
            "sync_results": [],
            "cas_tasks": [],
            "strm": None,
        }

    log.set_stage("linked_sync_prepare")
    log.section("联动流程")
    log.line(f"来源: {str(source or '').strip()}")
    log.line(f"追剧任务数: {len(batch_items)}")
    for item in batch_items:
        task_id_text = int(item.task_id or 0) or "-"
        log.line(
            "追剧任务: "
            f"uid={item.task_uid} task_id={task_id_text} "
            f"account_id={int(item.account_id)} savepath={item.savepath}"
        )

    # v2.66.0 (INV-32): 检查 IngestOwnership——无下游跨盘同步且落入活跃监控源目录时移交监控整理，
    # 不做全量 rebuild_dl302_strm 也不提前刷 Emby，仅置脏目录并 wake_monitor=True
    monitor_owned_ids: set[tuple[int, str]] = set()
    has_downstream = False
    try:
        from app.services.ingest_ownership import resolve_ingest_ownership

        with SessionLocal() as odb:
            for item in batch_items:
                acc_row = odb.get(DriveAccount, int(item.account_id)) if int(item.account_id or 0) > 0 else None
                acc_nm = str(getattr(acc_row, "name", "") or "")
                own = resolve_ingest_ownership(odb, account_name=acc_nm, savepath=item.savepath)
                if own.is_monitor_owned:
                    monitor_owned_ids.add((int(item.account_id), str(item.savepath or "").strip()))
            if monitor_owned_ids:
                has_downstream = _has_linked_sync(odb, batch_items, sync_task_uids)
    except Exception as own_exc:
        monitor_owned_ids.clear()
        logger.debug("drama_linked_pipeline resolve_ingest_ownership skipped: %s", own_exc)

    direct_items = [item for item in batch_items if (item.account_id, item.savepath) not in monitor_owned_ids]
    pre_sync_items = batch_items if has_downstream else direct_items
    successful_pre_refreshes = (
        _run_pre_sync_lsdir_refresh_stage(items=pre_sync_items, source=source, log=log) if pre_sync_items else []
    )
    ok_pairs = {(ctx.account_id, ctx.savepath) for ctx in successful_pre_refreshes}

    sync_results = run_linked_sync_tasks_blocking(
        [item.task_uid for item in batch_items],
        source=source,
        log=log,
        strategy_override_resolver=lambda task: _build_linked_sync_strategy_override(
            task,
            successful_pre_refreshes=successful_pre_refreshes,
        ),
        sync_task_uids_override=sync_task_uids,
    )

    all_monitor_handoff = not sync_results and not direct_items
    if all_monitor_handoff:
        cas_tasks, strm_result = [], {"ok": True, "skipped": True, "reason": "monitor_owned_handoff"}
        log.line("INFO: 追剧落点属于活跃监控源且无下游跨盘同步，已按 IngestOwnership 移交监控整理（跳过提前刷库）")
    else:
        delta_by_account, account_base_path, cas_base_path_by_account = _build_linked_stage_context(
            items=batch_items if sync_results else direct_items,
            sync_results=sync_results,
        )
        collected = {}
        refreshed = {(ctx.account_id, ctx.savepath): ctx for ctx in successful_pre_refreshes}
        for aid, path, _ in _collect_pre_refresh_requests(batch_items if sync_results else direct_items):
            ctx = refreshed.get((aid, path))
            ops = collected.setdefault(aid, [])
            delta = delta_by_account.setdefault(aid, {"dir_paths": {path}, "file_paths": set()})
            if ctx is None:
                delta.setdefault("repair_paths", set()).add(path)
            elif ctx.strm_reason == "streaming_rebuild":
                delta.setdefault("streaming_paths", set()).add(path)
            else:
                ops.extend(ctx.strm_ops)
                if ctx.review_paths:
                    delta.setdefault("review_paths", set()).update(ctx.review_paths)
        cas_tasks, strm_result = run_cas_strm_stage(
            collected=collected,
            delta_by_account=delta_by_account,
            account_base_path=account_base_path,
            cas_base_path_by_account=cas_base_path_by_account,
            source=source,
            log=log,
        )
    # v2.66.0 / v3.2.0-r15: 追剧联动/直存媒体库完成后统一发射 StorageMutationEvent；
    # 若 run_cas_strm_stage 已成功运行 STRM（或锁忙转入禁删补写），Emby 局部刷新已用真实 /strm/<账号>/... 路径接管，
    # 严禁再用云盘裸路径二次重复刷 Emby（仅纯挂载未启 STRM 场景保留 refresh_media=not is_handoff）。
    busy = (strm_result or {}).get("reason") == "strm_sync_running"
    queued = busy and strm_result.get("catchup_queued") and strm_result.get("catchup_job_id")
    reason = (strm_result or {}).get("reason")
    failed = bool(strm_result and not strm_result.get("ok") and reason != "output_cliff" and not queued)
    if failed and not busy and not strm_result.get("catchup_job_id"):
        _enqueue_catchup(strm_result, source)
    strm_handled_refresh = (
        (not all_monitor_handoff)
        and isinstance(strm_result, dict)
        and (
            bool(strm_result.get("ok"))
            or queued or strm_result.get("reason") == "output_cliff"
        )
        and not bool(strm_result.get("skipped"))
    )
    try:
        emptied = _emptied_sync_sources(sync_results)
    except Exception as exc:
        logger.warning("Linked sync deletion counts unavailable: %s", exc)
        emptied = set()
    try:
        from app.services.storage_mutation_bus import StorageMutationEvent, emit_storage_mutation_event

        for item in batch_items:
            sp_clean = str(item.savepath or "").strip()
            if any(aid == item.account_id and _is_within_base(base, sp_clean) for aid, base in emptied):
                continue
            if int(item.account_id or 0) > 0 and sp_clean:
                is_handoff = (not sync_results) and ((int(item.account_id), sp_clean) in monitor_owned_ids)
                emit_storage_mutation_event(
                    StorageMutationEvent(
                        account_id=int(item.account_id),
                        ops=["create"],
                        paths=[sp_clean],
                        source="drama:linked_pipeline",
                        write_through_done=(not is_handoff) and ((int(item.account_id), sp_clean) in ok_pairs),
                        rebuild_strm=False,
                        refresh_media=(not is_handoff) and (not strm_handled_refresh),
                        wake_monitor=is_handoff,
                    )
                )
    except Exception as bus_exc:
        logger.debug("drama_linked_pipeline emit_storage_mutation_event skipped: %s", bus_exc)
    return {
        "ok": not failed,
        **({"partial_failure": True, "reason": "strm_catchup_enqueue_failed" if busy else reason,
            "retryable": True} if failed else {}),
        "drama_task_uids": [item.task_uid for item in batch_items],
        "sync_results": sync_results,
        "cas_tasks": cas_tasks,
        "strm": strm_result,
    }


def run_drama_linked_pipeline(
    *,
    drama_task_uid: str,
    drama_task_id: int | None,
    drama_account_id: int,
    drama_savepath: str,
    changed_relative_dirs: list[str] | None,
    source: str,
    log: ExecutionLog | None = None,
    sync_task_uids: list[str] | None = None,
) -> dict[str, Any]:
    log = log or ExecutionLog()
    drama_uid = str(drama_task_uid or "").strip()
    if not drama_uid:
        raise ValueError("missing drama_task_uid")
    if drama_account_id <= 0:
        raise ValueError("missing drama_account_id")
    drama_save = _norm_abs_path(drama_savepath)
    if not drama_save:
        raise ValueError("missing drama_savepath")
    result = run_drama_linked_batch_pipeline(
        items=[
            DramaLinkedBatchItem(
                task_uid=drama_uid,
                task_id=int(drama_task_id or 0) or None,
                account_id=int(drama_account_id),
                savepath=drama_save,
                changed_relative_dirs=changed_relative_dirs,
            )
        ],
        source=source,
        log=log,
        sync_task_uids=sync_task_uids,
    )
    result["drama_task_uid"] = drama_uid
    return result
