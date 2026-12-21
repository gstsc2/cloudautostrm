"""库内重整异步作业状态持久化、线程池生命周期、退避原语与作业提交。"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import random
import threading
import time
from typing import Any, Callable
import uuid

from sqlalchemy.orm import Session

from app.models.operation_log import OperationLog
from app.services import operation_logs
from app.services.background_jobs import BackgroundJobExecutorProxy, JobContext, background_job_manager

logger = logging.getLogger(__name__)

_REPAIR_LOCK = threading.Lock()
_ACTIVE_ROOTS: dict[str, dict[str, Any]] = {}
# 兼容代理：底层已统一归口 BackgroundJobManager("library_repair", max_concurrency=2)
_REPAIR_EXECUTOR = BackgroundJobExecutorProxy("library_repair", max_workers=2)
_REPAIR_JOBS: dict[str, dict[str, Any]] = {}
_REPAIR_CANCEL_EVENTS: dict[str, threading.Event] = {}
_MAX_RETAINED_JOBS = 40
_CONSECUTIVE_FAILURE_CIRCUIT_LIMIT = 10
_REPAIR_JOBS_CONFIG_KEY = "library_repair_jobs_state"
_REPAIR_JOBS_LOADED_FROM_DB = False
_LAST_JOBS_PERSIST_MONO = 0.0
_PERSIST_THROTTLE_SEC = 5.0


def _compact_job_for_persist(job: dict[str, Any]) -> dict[str, Any]:
    """裁剪掉超大预览 items 列表，仅持久化前端轮询与重启恢复所需的作业快照。"""
    snap = _serialize_repair_job(job, include_result=False)
    res = job.get("result")
    if isinstance(res, dict):
        slim_res = {k: v for k, v in res.items() if k != "items"}
        if "items" in res and isinstance(res["items"], list):
            slim_res["items_count"] = len(res["items"])
        snap["result"] = slim_res
    return snap


def _persist_repair_jobs_snapshot(*, force: bool = False) -> None:
    """将近期异步库内重整作业快照写入 SystemConfig，防止重启后状态丢失或轮询 404。"""
    global _LAST_JOBS_PERSIST_MONO
    now_mono = time.monotonic()
    with _REPAIR_LOCK:
        if not force and (now_mono - _LAST_JOBS_PERSIST_MONO) < _PERSIST_THROTTLE_SEC:
            return
        _LAST_JOBS_PERSIST_MONO = now_mono
        ordered = sorted(
            _REPAIR_JOBS.values(),
            key=lambda j: str(j.get("updated_at") or j.get("started_at") or ""),
            reverse=True,
        )[:_MAX_RETAINED_JOBS]
        payload = [_compact_job_for_persist(j) for j in ordered]
    try:
        from app.db.session import SessionLocal
        from app.services.system_config_store import write_config_raw

        with SessionLocal() as db:
            write_config_raw(db, _REPAIR_JOBS_CONFIG_KEY, payload, commit=True)
    except Exception as exc:
        logger.debug("persist library_repair_jobs_state skipped: %s", exc)


def recover_library_repair_jobs_on_startup(*, mark_running_interrupted: bool = True) -> int:
    """启动或首次查询时从 SystemConfig 加载历史作业；把上次进程遗留的 running 标记为 interrupted。"""
    global _REPAIR_JOBS_LOADED_FROM_DB
    recovered = 0
    parsed: Any = None
    try:
        from app.db.session import SessionLocal
        from app.services.system_config_store import read_config_raw

        with SessionLocal() as db:
            parsed = read_config_raw(db, _REPAIR_JOBS_CONFIG_KEY)
    except Exception as exc:
        logger.debug("recover_library_repair_jobs_on_startup read skipped: %s", exc)

    items: list[dict[str, Any]] = []
    if isinstance(parsed, list):
        items = [it for it in parsed if isinstance(it, dict) and it.get("job_id")]

    now_iso = datetime.now(timezone.utc).isoformat()
    changed = False
    with _REPAIR_LOCK:
        _REPAIR_JOBS_LOADED_FROM_DB = True
        for snap in items:
            jid = str(snap.get("job_id") or "").strip()
            if not jid or jid in _REPAIR_JOBS:
                continue
            job = dict(snap)
            job.setdefault("updated_mono", time.monotonic())
            if mark_running_interrupted and not job.get("finished"):
                job["status"] = "interrupted"
                job["finished"] = True
                job["finished_at"] = job.get("finished_at") or now_iso
                job["updated_at"] = now_iso
                job["message"] = "服务重启导致后台重整任务中断；已完成项均已写入台账可回滚"
                recovered += 1
                changed = True
            _REPAIR_JOBS[jid] = job
    if changed:
        _persist_repair_jobs_snapshot(force=True)
    return recovered


def shutdown_library_repair_executor(*, wait: bool = False) -> None:
    """服务退出时优雅通知运行中库内重整任务取消并持久化作业快照（执行池已归口 BackgroundJobManager）。"""
    _ = wait
    with _REPAIR_LOCK:
        for ev in _REPAIR_CANCEL_EVENTS.values():
            ev.set()
    _persist_repair_jobs_snapshot(force=True)

# 按网盘驱动配置逐文件写操作节流抖动（秒），防大批量重整触发上游 429/风控
_DRIVE_WRITE_PACING: dict[str, tuple[float, float]] = {
    "115": (0.35, 0.60),
    "quark": (0.20, 0.35),
    "uc": (0.20, 0.35),
    "cloud189": (0.12, 0.25),
    "aliyun": (0.12, 0.25),
}
_DEFAULT_WRITE_PACING = (0.12, 0.25)


class _LibraryRepairCancelled(Exception):
    """内部控制异常：用户手动请求安全停止当前库内重整任务。"""


def _is_rate_limit_error(exc: Exception | str) -> bool:
    txt = str(exc or "").lower()
    return any(k in txt for k in ("429", "too many request", "rate limit", "throttl", "频繁", "限流", "请求过快"))


def _sleep_cancelable(seconds: float, cancel_event: threading.Event | None) -> bool:
    """可中断睡眠；若期间收到取消信号返回 True。"""
    if seconds <= 0:
        return bool(cancel_event is not None and cancel_event.is_set())
    if cancel_event is None:
        time.sleep(seconds)
        return False
    return bool(cancel_event.wait(seconds))


def _call_drive_write_with_backoff(
    fn: Callable[..., Any],
    *args: Any,
    cancel_event: threading.Event | None = None,
    max_retries: int = 2,
    **kwargs: Any,
) -> Any:
    """对网盘 rename / move 等写操作提供 429/限流短指数退避重试。"""
    delays = (1.5, 3.5)
    for attempt in range(max_retries + 1):
        try:
            resp = fn(*args, **kwargs)
            if isinstance(resp, dict) and resp.get("code") not in (None, 0, "0"):
                msg = str(resp.get("message") or resp.get("msg") or "")
                if attempt < max_retries and _is_rate_limit_error(msg):
                    wait_s = delays[min(attempt, len(delays) - 1)]
                    logger.warning("library_repair 上游限流重试 attempt=%d wait=%.1fs msg=%s", attempt + 1, wait_s, msg[:120])
                    if _sleep_cancelable(wait_s, cancel_event):
                        raise _LibraryRepairCancelled("用户已取消")
                    continue
            return resp
        except _LibraryRepairCancelled:
            raise
        except Exception as exc:
            if attempt < max_retries and _is_rate_limit_error(exc):
                wait_s = delays[min(attempt, len(delays) - 1)]
                logger.warning("library_repair 上游异常限流重试 attempt=%d wait=%.1fs err=%s", attempt + 1, wait_s, exc)
                if _sleep_cancelable(wait_s, cancel_event):
                    raise _LibraryRepairCancelled("用户已取消")
                continue
            raise


def _prune_old_jobs_locked() -> None:
    if len(_REPAIR_JOBS) <= _MAX_RETAINED_JOBS:
        return
    finished_keys = [
        (jid, float(job.get("updated_mono") or 0.0))
        for jid, job in _REPAIR_JOBS.items()
        if job.get("finished")
    ]
    finished_keys.sort(key=lambda pair: pair[1])
    overflow = len(_REPAIR_JOBS) - _MAX_RETAINED_JOBS
    for jid, _ in finished_keys[:overflow]:
        _REPAIR_JOBS.pop(jid, None)
        _REPAIR_CANCEL_EVENTS.pop(jid, None)


def _update_repair_job(job_id: str | None, **fields: Any) -> None:
    if not job_id:
        return
    now_iso = datetime.now(timezone.utc).isoformat()
    now_mono = time.monotonic()
    should_force_persist = False
    with _REPAIR_LOCK:
        job = _REPAIR_JOBS.get(job_id)
        if job is None:
            return
        prev_stage = job.get("stage")
        prev_finished = bool(job.get("finished"))
        job.update(fields)
        job["updated_at"] = now_iso
        job["updated_mono"] = now_mono
        _prune_old_jobs_locked()
        if bool(job.get("finished")) != prev_finished or job.get("stage") != prev_stage or fields.get("cancel_requested"):
            should_force_persist = True
    _persist_repair_jobs_snapshot(force=should_force_persist)


def _serialize_repair_job(job: dict[str, Any], *, include_result: bool = True) -> dict[str, Any]:
    out: dict[str, Any] = {
        "job_id": job["job_id"],
        "action": job["action"],
        "root": job["root"],
        "status": job["status"],
        "finished": bool(job.get("finished")),
        "stage": str(job.get("stage") or ""),
        "done": int(job.get("done") or 0),
        "total": int(job.get("total") or 0),
        "current_file": str(job.get("current_file") or ""),
        "message": str(job.get("message") or ""),
        "moved": int(job.get("moved") or 0),
        "renamed": int(job.get("renamed") or 0),
        "failed": int(job.get("failed") or 0),
        "cancelled": bool(job.get("cancelled")),
        "cancel_requested": bool(job.get("cancel_requested")),
        "circuit_broken": bool(job.get("circuit_broken")),
        "error": job.get("error"),
        "error_code": job.get("error_code"),
        "started_at": job.get("started_at"),
        "updated_at": job.get("updated_at"),
        "finished_at": job.get("finished_at"),
    }
    if include_result:
        out["result"] = job.get("result")
    return out


def get_library_repair_job(job_id: str) -> dict[str, Any]:
    from app.core.errors import not_found

    clean_id = str(job_id or "").strip()
    if not _REPAIR_JOBS_LOADED_FROM_DB:
        recover_library_repair_jobs_on_startup(mark_running_interrupted=False)
    with _REPAIR_LOCK:
        job = _REPAIR_JOBS.get(clean_id)
        if job is None:
            raise not_found("LIBRARY_REPAIR_JOB_NOT_FOUND", f"库内重整后台任务不存在或已过期：{clean_id}")
        return _serialize_repair_job(job, include_result=True)


def cancel_library_repair_job(job_id: str) -> dict[str, Any]:
    from app.core.errors import not_found

    clean_id = str(job_id or "").strip()
    with _REPAIR_LOCK:
        job = _REPAIR_JOBS.get(clean_id)
        if job is None:
            raise not_found("LIBRARY_REPAIR_JOB_NOT_FOUND", f"库内重整后台任务不存在或已过期：{clean_id}")
        ev = _REPAIR_CANCEL_EVENTS.get(clean_id)
        if ev is not None:
            ev.set()
        if not job.get("finished"):
            job["cancel_requested"] = True
            job["message"] = "正在安全停止（当前文件处理完毕后中止并保留台账）..."
            job["updated_at"] = datetime.now(timezone.utc).isoformat()
            job["updated_mono"] = time.monotonic()
        snap = _serialize_repair_job(job, include_result=False)
    try:
        background_job_manager.cancel("library_repair", clean_id)
    except Exception as exc:
        logger.debug("cancel library_repair job in background_job_manager ignored job=%s err=%s", clean_id, exc)
    return snap



def submit_library_repair_preview_job(
    *,
    root: str = "/媒体库",
    scope: str | None = None,
    media_type: str = "auto",
    account_id: int | None = None,
    account_name: str | None = None,
    max_items: int = 200,
    use_tmdb: bool = True,
    ai_enabled: bool = True,
    include_variety: bool = False,
    variety_mode: str | None = None,
    variety_extra_policy: str | None = None,
    ignore_path_prior: bool = False,
    do_rename: bool = True,
    do_move: bool = True,
    target_dir: str | None = None,
    do_scrape: bool = False,
    scrape_overwrite: bool = True,
    adapter_override: Any = None,
) -> dict[str, Any]:
    """提交异步后台预览任务到有界线程池，立即返回 job_id（避免同步长请求断联与假卡死）。"""
    from app.core.errors import bad_request, conflict
    from app.db.session import SessionLocal
    from app.services.library_repair.helpers import (
        _is_within_root,
        _norm_root,
        _normalize_optional_target_dir,
        _resolve_preview_scope,
    )

    if not do_rename and not do_move and not do_scrape:
        raise bad_request("LIBRARY_REPAIR_NO_ACTION", "请至少勾选「重新命名」「移动位置」或「重新刮削」中的一项")
    if do_move:
        _normalize_optional_target_dir(target_dir)

    root_norm = _norm_root(root)
    scan_root, _ = _resolve_preview_scope(root_norm, scope)
    if not _is_within_root(scan_root, root_norm):
        raise bad_request("LIBRARY_REPAIR_OUTSIDE_ROOT", f"范围 {scan_root} 越界，必须位于 {root_norm} 内")

    with _REPAIR_LOCK:
        active_info = _ACTIVE_ROOTS.get(root_norm)
        if active_info is None:
            for j in _REPAIR_JOBS.values():
                if j.get("root") == root_norm and not j.get("finished"):
                    active_info = {"root": root_norm, "action": j.get("action"), "job_id": j.get("job_id")}
                    break
        if active_info is not None:
            raise conflict(
                "LIBRARY_REPAIR_BUSY",
                f"目录 {root_norm} 已有库内重整任务正在执行（{active_info.get('action') or 'running'}），请稍后重试",
                detail=json.dumps(active_info, ensure_ascii=False),
            )
        job_id = uuid.uuid4().hex[:12]
        cancel_ev = threading.Event()
        now_iso = datetime.now(timezone.utc).isoformat()
        _REPAIR_CANCEL_EVENTS[job_id] = cancel_ev
        _REPAIR_JOBS[job_id] = {
            "job_id": job_id,
            "action": "preview",
            "root": root_norm,
            "status": "running",
            "finished": False,
            "stage": "scan",
            "done": 0,
            "total": 0,
            "current_file": "",
            "message": "任务已提交，正在初始化扫描...",
            "moved": 0,
            "renamed": 0,
            "failed": 0,
            "cancelled": False,
            "cancel_requested": False,
            "circuit_broken": False,
            "result": None,
            "error": None,
            "error_code": None,
            "started_at": now_iso,
            "updated_at": now_iso,
            "updated_mono": time.monotonic(),
            "finished_at": None,
        }
        _prune_old_jobs_locked()

    def _worker(ctx: JobContext) -> None:
        ctx.heartbeat.beat("scan", progress="正在扫描库内目录...", done=0, total=0)
        with SessionLocal() as bg_db:
            try:
                from app.services.library_repair import service as _lr_svc
                res = _lr_svc.preview_library_repair(
                    bg_db,
                    root=root,
                    scope=scope,
                    media_type=media_type,
                    account_id=account_id,
                    account_name=account_name,
                    max_items=max_items,
                    use_tmdb=use_tmdb,
                    ai_enabled=ai_enabled,
                    include_variety=include_variety,
                    variety_mode=variety_mode,
                    variety_extra_policy=variety_extra_policy,
                    ignore_path_prior=ignore_path_prior,
                    do_rename=do_rename,
                    do_move=do_move,
                    target_dir=target_dir,
                    do_scrape=do_scrape,
                    scrape_overwrite=scrape_overwrite,
                    adapter_override=adapter_override,
                    job_id=job_id,
                    cancel_event=cancel_ev,
                )
                bg_db.commit()
                _update_repair_job(
                    job_id,
                    status="success",
                    finished=True,
                    stage="done",
                    done=int(res.get("total_scanned") or 0),
                    total=int(res.get("total_scanned") or 0),
                    message=f"预览完成（计划 #{res.get('plan_id')}）：共扫描 {res.get('total_scanned', 0)} 个文件",
                    result=res,
                    finished_at=datetime.now(timezone.utc).isoformat(),
                )
            except _LibraryRepairCancelled:
                bg_db.rollback()
                _update_repair_job(
                    job_id,
                    status="cancelled",
                    finished=True,
                    stage="cancelled",
                    cancelled=True,
                    message="预览任务已取消",
                    finished_at=datetime.now(timezone.utc).isoformat(),
                )
            except Exception as exc:
                bg_db.rollback()
                err_code = getattr(exc, "code", None)
                err_msg = str(getattr(exc, "message", None) or exc)
                logger.warning("library_repair async preview failed job=%s err=%s", job_id, err_msg)
                _update_repair_job(
                    job_id,
                    status="failed",
                    finished=True,
                    stage="failed",
                    error=err_msg,
                    error_code=str(err_code) if err_code else None,
                    message=err_msg,
                    finished_at=datetime.now(timezone.utc).isoformat(),
                )

    def _on_queued_cancel() -> None:
        _update_repair_job(
            job_id,
            status="cancelled",
            finished=True,
            stage="cancelled",
            cancelled=True,
            message="预览任务在排队阶段已取消",
            finished_at=datetime.now(timezone.utc).isoformat(),
        )

    try:
        background_job_manager.submit(
            "library_repair",
            _worker,
            name=f"库内重整预览:{root_norm}",
            max_concurrency=2,
            job_id=job_id,
            cancel_event=cancel_ev,
            on_cancel=_on_queued_cancel,
            stoppable=True,
        )
    except Exception:
        with _REPAIR_LOCK:
            _REPAIR_JOBS.pop(job_id, None)
            _REPAIR_CANCEL_EVENTS.pop(job_id, None)
        raise
    return {
        "ok": True,
        "accepted": True,
        **get_library_repair_job(job_id),
    }


def submit_library_repair_apply_job(
    db: Session,
    *,
    plan_id: int | None = None,
    items: list[dict[str, Any]] | None = None,
    root: str = "/媒体库",
    target_dir: str | None = None,
    account_id: int | None = None,
    account_name: str | None = None,
    dry_run: bool = False,
    cleanup_empty_dirs: bool = False,
    refresh_strm: bool = True,
    refresh_emby: bool = False,
    do_scrape: bool | None = None,
    scrape_overwrite: bool | None = None,
    download_images: bool = True,
    force: bool = False,
    rules_generation: int | None = None,
    rules_fingerprint: str | None = None,
    manually_edited: bool = False,
    adapter_override: Any = None,
    max_consecutive_failures: int = _CONSECUTIVE_FAILURE_CIRCUIT_LIMIT,
) -> dict[str, Any]:
    """提交异步后台执行任务到有界线程池，立即返回 job_id（提交前同步校验上限与互斥锁）。"""
    from app.core.errors import bad_request, conflict
    from app.db.session import SessionLocal
    from app.services.library_repair.helpers import _norm_root, _normalize_optional_target_dir
    from app.services.library_repair.service import _validate_apply_items_within_root
    from app.services.rules_bundle_tuf import verify_library_repair_plan_generation

    root_norm, plan_items, plan_target_dir, pdetail = _norm_root(root), [], None, None
    if plan_id:
        plan_row = db.get(OperationLog, int(plan_id))
        if plan_row is None or plan_row.module != "library_repair":
            raise bad_request("LIBRARY_REPAIR_PLAN_NOT_FOUND", "指定的预览计划不存在")
        pdetail = operation_logs.safe_load_detail_json(plan_row.detail_json)
        if pdetail.get("_corrupted") and items is None:
            raise bad_request("LIBRARY_REPAIR_PLAN_CORRUPTED", "历史预览计划明细因早期超长截断已损坏，请重新执行一次「预览重整」后再应用")
        root_norm, plan_target_dir = _norm_root(pdetail.get("root") or root_norm), pdetail.get("target_dir")
        account_id, account_name = account_id or pdetail.get("account_id"), account_name or pdetail.get("account_name")
        plan_items = list(pdetail.get("items") or [])
    if items is not None:
        plan_items = list(items)
    verify_library_repair_plan_generation(
        pdetail=pdetail, plan_items=plan_items, rules_generation=rules_generation, rules_fingerprint=rules_fingerprint,
        manually_edited=manually_edited, cleanup_empty_dirs=cleanup_empty_dirs, dry_run=dry_run,
    )
    target_dir_norm = _normalize_optional_target_dir(target_dir if target_dir is not None else plan_target_dir)
    actionable = [it for it in plan_items if str(it.get("action") or "") in ("rename_only", "move", "merge", "scrape_only")]
    if len(actionable) > 200 and not force:
        raise bad_request("LIBRARY_REPAIR_LIMIT_EXCEEDED", f"单次重整超过 200 个文件（当前 {len(actionable)}），请分批或显式传 force=true")
    _validate_apply_items_within_root(actionable, root_norm, target_dir_norm)

    with _REPAIR_LOCK:
        active_info = _ACTIVE_ROOTS.get(root_norm)
        if active_info is None:
            for j in _REPAIR_JOBS.values():
                if j.get("root") == root_norm and not j.get("finished"):
                    active_info = {"root": root_norm, "action": j.get("action"), "job_id": j.get("job_id")}
                    break
        if active_info is not None:
            raise conflict(
                "LIBRARY_REPAIR_BUSY",
                f"目录 {root_norm} 已有重整任务正在执行（{active_info.get('action') or 'running'}）",
                detail=json.dumps(active_info, ensure_ascii=False),
            )
        job_id = uuid.uuid4().hex[:12]
        cancel_ev = threading.Event()
        now_iso = datetime.now(timezone.utc).isoformat()
        _REPAIR_CANCEL_EVENTS[job_id] = cancel_ev
        _REPAIR_JOBS[job_id] = {
            "job_id": job_id,
            "action": "apply",
            "root": root_norm,
            "status": "running",
            "finished": False,
            "stage": "apply",
            "done": 0,
            "total": len(actionable),
            "current_file": "",
            "message": f"任务已提交（共 {len(actionable)} 个文件待处理）...",
            "moved": 0,
            "renamed": 0,
            "failed": 0,
            "cancelled": False,
            "cancel_requested": False,
            "circuit_broken": False,
            "result": None,
            "error": None,
            "error_code": None,
            "started_at": now_iso,
            "updated_at": now_iso,
            "updated_mono": time.monotonic(),
            "finished_at": None,
        }
        _prune_old_jobs_locked()

    items_copy = list(plan_items)

    def _worker(ctx: JobContext) -> None:
        ctx.heartbeat.beat("apply", progress=f"正在执行库内重整（{len(actionable)} 个文件）...", done=0, total=len(actionable))
        with SessionLocal() as bg_db:
            try:
                from app.services.library_repair import service as _lr_svc
                res = _lr_svc.apply_library_repair(
                    bg_db,
                    plan_id=plan_id,
                    items=items_copy,
                    root=root_norm,
                    target_dir=target_dir_norm,
                    account_id=account_id,
                    account_name=account_name,
                    dry_run=dry_run,
                    cleanup_empty_dirs=cleanup_empty_dirs,
                    refresh_strm=refresh_strm,
                    refresh_emby=refresh_emby,
                    do_scrape=do_scrape,
                    scrape_overwrite=scrape_overwrite,
                    download_images=download_images,
                    force=force,
                    adapter_override=adapter_override,
                    job_id=job_id,
                    cancel_event=cancel_ev,
                    max_consecutive_failures=max_consecutive_failures,
                )
                is_cancelled = bool(res.get("cancelled"))
                is_cb = bool(res.get("circuit_broken"))
                res_status = str(res.get("status") or "").strip().lower()
                if is_cancelled:
                    final_status = "cancelled"
                elif res_status in {"success", "partial", "failed"}:
                    final_status = res_status
                else:
                    final_status = "success" if res.get("ok") else "partial"
                msg_done = (
                    f"已安全停止（批次 #{res.get('batch_id')}）：移动 {res.get('moved', 0)} / 改名 {res.get('renamed', 0)} / 失败 {res.get('failed', 0)}"
                    if is_cancelled
                    else (
                        f"已触发连续失败熔断（批次 #{res.get('batch_id')}）：移动 {res.get('moved', 0)} / 改名 {res.get('renamed', 0)} / 失败 {res.get('failed', 0)}"
                        if is_cb
                        else f"重整完成（批次 #{res.get('batch_id')}）：移动 {res.get('moved', 0)} / 改名 {res.get('renamed', 0)} / 失败 {res.get('failed', 0)}"
                    )
                )
                _update_repair_job(
                    job_id,
                    status=final_status,
                    finished=True,
                    stage="done",
                    moved=int(res.get("moved") or 0),
                    renamed=int(res.get("renamed") or 0),
                    failed=int(res.get("failed") or 0),
                    cancelled=is_cancelled,
                    circuit_broken=is_cb,
                    message=msg_done,
                    result=res,
                    finished_at=datetime.now(timezone.utc).isoformat(),
                )
            except Exception as exc:
                bg_db.rollback()
                err_code = getattr(exc, "code", None)
                err_msg = str(getattr(exc, "message", None) or exc)
                logger.warning("library_repair async apply failed job=%s err=%s", job_id, err_msg)
                _update_repair_job(
                    job_id,
                    status="failed",
                    finished=True,
                    stage="failed",
                    error=err_msg,
                    error_code=str(err_code) if err_code else None,
                    message=err_msg,
                    finished_at=datetime.now(timezone.utc).isoformat(),
                )

    def _on_queued_cancel() -> None:
        _update_repair_job(
            job_id,
            status="cancelled",
            finished=True,
            stage="cancelled",
            cancelled=True,
            message="重整任务在排队阶段已取消",
            finished_at=datetime.now(timezone.utc).isoformat(),
        )

    try:
        background_job_manager.submit(
            "library_repair",
            _worker,
            name=f"库内重整执行:{root_norm}",
            max_concurrency=2,
            job_id=job_id,
            cancel_event=cancel_ev,
            on_cancel=_on_queued_cancel,
            stoppable=True,
        )
    except Exception:
        with _REPAIR_LOCK:
            _REPAIR_JOBS.pop(job_id, None)
            _REPAIR_CANCEL_EVENTS.pop(job_id, None)
        raise
    return {
        "ok": True,
        "accepted": True,
        **get_library_repair_job(job_id),
    }

