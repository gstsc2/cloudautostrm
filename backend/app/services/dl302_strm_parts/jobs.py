"""后台异步 STRM 全量/增量同步作业管理器（进度条、安全暂停与断点列表）。"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import threading
import time
from typing import Any
import uuid

from fastapi import Request
from sqlalchemy.orm import Session

from app.services.background_jobs import BackgroundJobExecutorProxy, JobContext, background_job_manager

logger = logging.getLogger(__name__)


def _facade():
    from app.services import dl302_strm

    return dl302_strm

_STRM_SYNC_JOBS_LOCK = threading.Lock()
_STRM_SYNC_JOBS: dict[str, dict[str, Any]] = {}
_STRM_SYNC_CANCEL_EVENTS: dict[str, threading.Event] = {}
# 兼容代理：底层已统一归口 BackgroundJobManager("strm_sync", max_concurrency=2)
_STRM_SYNC_EXECUTOR = BackgroundJobExecutorProxy("strm_sync", max_workers=2)
_MAX_RETAINED_STRM_SYNC_JOBS = 20


def shutdown_strm_sync_executor(*, wait: bool = False) -> None:
    """服务退出时优雅通知运行中 STRM 同步任务取消（执行池已归口 BackgroundJobManager）。"""
    _ = wait
    with _STRM_SYNC_JOBS_LOCK:
        for ev in _STRM_SYNC_CANCEL_EVENTS.values():
            ev.set()


def _now_utc_z() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _prune_old_strm_sync_jobs_locked() -> None:
    if len(_STRM_SYNC_JOBS) <= _MAX_RETAINED_STRM_SYNC_JOBS:
        return
    finished = [
        (jid, float(item.get("_started_mono") or 0.0))
        for jid, item in _STRM_SYNC_JOBS.items()
        if item.get("finished")
    ]
    finished.sort(key=lambda pair: pair[1])
    for jid, _ in finished[: max(0, len(_STRM_SYNC_JOBS) - _MAX_RETAINED_STRM_SYNC_JOBS)]:
        _STRM_SYNC_JOBS.pop(jid, None)
        _STRM_SYNC_CANCEL_EVENTS.pop(jid, None)


def _public_strm_sync_job(job: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in job.items() if not k.startswith("_")}
    started_mono = float(job.get("_started_mono") or 0.0)
    finished_mono = float(job.get("_finished_mono") or 0.0)
    if started_mono > 0:
        end_mono = finished_mono if finished_mono > 0 else time.monotonic()
        out["elapsed_sec"] = round(max(0.0, end_mono - started_mono), 1)
    else:
        out["elapsed_sec"] = 0.0
    return out


def _update_strm_sync_job(job_id: str, **updates: Any) -> None:
    with _STRM_SYNC_JOBS_LOCK:
        job = _STRM_SYNC_JOBS.get(job_id)
        if not job:
            return
        job.update(updates)
        job["updated_at"] = _now_utc_z()
        if updates.get("finished") and not job.get("_finished_mono"):
            job["_finished_mono"] = time.monotonic()


def list_strm_scan_checkpoints(db: Session) -> list[dict[str, Any]]:
    """汇总全部启用网盘账号已暂停/中断（非当前运行中）的扫盘断点，供前端展示「从断点继续」横幅。"""
    from app.services.drive_account_lsdir_scan import get_running_scan_account_ids
    from app.services.drive_account_lsdir_static_state import get_lsdir_checkpoint_summary

    running_ids = get_running_scan_account_ids()
    items: list[dict[str, Any]] = []
    for acc in _facade().list_strm_source_accounts(db):
        acc_id = int(acc.id)
        if acc_id in running_ids:
            # v2.46.2: 正在后台活跃扫盘的账号绝不误报为“中断断点”，由 running_scans 通道展示实时进度
            continue
        cp = get_lsdir_checkpoint_summary(acc_id, str(acc.drive_type or ""))
        if cp:
            cp["account_name"] = str(acc.name or f"#{acc.id}")
            if str(cp.get("status") or "").strip().lower() == "running":
                # 进程重启/异常退出后残余的 running 断点归为可续扫中断态
                cp["status"] = "interrupted"
            items.append(cp)
    return items


def list_running_strm_background_scans(db: Session) -> list[dict[str, Any]]:
    """v2.46.2: 汇总当前后台正在实时扫盘的账号进度（含开机续扫/账号重建触发），供 STRM 运维页展示与一键安全暂停。"""
    from app.services import drive_account_lsdir_refresh_status as refresh_status
    from app.services.drive_account_lsdir_scan import get_running_scan_account_ids
    from app.services.drive_account_lsdir_static_state import get_lsdir_checkpoint_summary

    running_ids = get_running_scan_account_ids()
    if not running_ids:
        return []
    out: list[dict[str, Any]] = []
    for acc in _facade().list_strm_source_accounts(db):
        acc_id = int(acc.id)
        if acc_id not in running_ids:
            continue
        st = refresh_status.get_status(acc_id) or {}
        cp = get_lsdir_checkpoint_summary(acc_id, str(acc.drive_type or "")) or {}
        scanned_dirs = max(int(st.get("scanned_dirs") or 0), int(cp.get("scanned_dirs") or 0))
        cached_items = max(int(st.get("cached_items") or 0), int(cp.get("cached_items") or 0))
        pending_dirs = int(st.get("pending_dirs") or 0) or int(cp.get("pending_dirs") or 0)
        out.append(
            {
                "account_id": acc_id,
                "account_name": str(acc.name or f"#{acc_id}"),
                "drive_type": str(acc.drive_type or ""),
                "status": "running",
                "base_path": str(st.get("savepath") or cp.get("base_path") or "/"),
                "current_path": str(st.get("current_path") or ""),
                "source": str(st.get("source") or "background"),
                "scanned_dirs": scanned_dirs,
                "pending_dirs": pending_dirs,
                "cached_items": cached_items,
                "updated_at": str(st.get("updated_at") or cp.get("saved_at") or "") or None,
            }
        )
    return out


def pause_strm_account_scan(account_id: int) -> dict[str, Any]:
    """v2.46.2: 安全暂停指定账号正在运行的后台目录缓存扫盘并保留断点。"""
    from app.services.drive_account_lsdir_scan import is_account_scan_running, request_account_scan_pause

    aid = int(account_id)
    if not is_account_scan_running(aid):
        return {
            "ok": True,
            "account_id": aid,
            "running": False,
            "message": "该账号当前未在后台扫盘",
        }
    request_account_scan_pause(aid)
    return {
        "ok": True,
        "account_id": aid,
        "running": True,
        "message": "已发送安全暂停信号，当前目录批次落库后将自动保留断点并停止",
    }


def get_strm_sync_job(job_id: str) -> dict[str, Any]:
    with _STRM_SYNC_JOBS_LOCK:
        job = _STRM_SYNC_JOBS.get(str(job_id or "").strip())
        if not job:
            return {"ok": False, "found": False, "job_id": str(job_id or ""), "message": "同步任务不存在或已过期"}
        return {"ok": True, "found": True, **_public_strm_sync_job(job)}


def get_active_strm_sync_job(db: Session) -> dict[str, Any]:
    """返回当前正在运行或最近一次的后台 STRM 同步任务、可续扫断点列表及已启用账号清单。"""
    active: dict[str, Any] | None = None
    latest: dict[str, Any] | None = None
    with _STRM_SYNC_JOBS_LOCK:
        ordered = sorted(
            _STRM_SYNC_JOBS.values(),
            key=lambda it: float(it.get("_started_mono") or 0.0),
            reverse=True,
        )
        for item in ordered:
            if not item.get("finished"):
                active = _public_strm_sync_job(item)
                break
        if ordered:
            latest = _public_strm_sync_job(ordered[0])

    accounts_meta = [
        {
            "id": int(a.id),
            "name": str(a.name or f"#{a.id}"),
            "drive_type": str(a.drive_type or ""),
        }
        for a in _facade().list_strm_source_accounts(db)
    ]
    return {
        "ok": True,
        "active_job": active,
        "latest_job": latest,
        "checkpoints": list_strm_scan_checkpoints(db),
        "running_scans": list_running_strm_background_scans(db),
        "accounts": accounts_meta,
    }


def pause_strm_sync_job(job_id: str) -> dict[str, Any]:
    """安全暂停运行中的 STRM 同步任务：通知扫盘线程立即落盘断点并优雅中止。"""
    from app.services.drive_account_lsdir_scan import request_account_scan_pause

    jid = str(job_id or "").strip()
    with _STRM_SYNC_JOBS_LOCK:
        job = _STRM_SYNC_JOBS.get(jid)
        ev = _STRM_SYNC_CANCEL_EVENTS.get(jid)
        if not job or ev is None:
            return {"ok": False, "found": False, "job_id": jid, "message": "同步任务不存在或已结束"}
        if job.get("finished"):
            return {"ok": True, "already_finished": True, **_public_strm_sync_job(job)}
        ev.set()
        job["pause_requested"] = True
        job["message"] = "正在安全暂停并保存当前扫盘断点，请稍候..."
        job["updated_at"] = _now_utc_z()
        target_account_ids = list(job.get("account_ids") or [])
        snap = _public_strm_sync_job(job)

    for aid in target_account_ids:
        try:
            request_account_scan_pause(int(aid))
        except Exception as exc:
            logger.debug("request_account_scan_pause failed account_id=%s err=%s", aid, exc)
    return {"ok": True, **snap}


def submit_strm_sync_job(
    db: Session,
    *,
    request: Request | None = None,
    mode: str = "full",
    account_ids: list[int] | None = None,
    dry_run: bool = False,
    prune_orphans: bool = False,
    refresh_first: bool = True,
    include_staging: bool = False,
    request_interval_sec: float | None = None,
    max_concurrency: int | None = None,
    skip_static_if_cached: bool | None = None,
    trigger: str = "manual",
) -> dict[str, Any]:
    """提交后台异步 STRM 全量/增量同步任务（彻底避免大库 HTTP 超时，支持实时进度条与安全暂停续扫）。"""
    from app.db.session import SessionLocal

    sync_mode = "full" if str(mode or "").strip().lower() == "full" else "incremental"
    config = _facade().load_effective_strm_config(db)
    if not bool(config.get("strm_enabled")):
        return {
            "ok": False,
            "mode": sync_mode,
            "reason": "strm_disabled",
            "message": "STRM 未启用，请先开启「开启生成 STRM」并保存",
        }
    prefix_url = _facade().ensure_strm_prefix_url(db, request, persist_if_empty=True) or str(config.get("strm_prefix_url") or "").strip()
    if not prefix_url:
        return {
            "ok": False,
            "mode": sync_mode,
            "reason": "no_prefix_url",
            "message": "STRM 前缀 URL 为空，无法同步",
        }

    root_dir = str(config.get("strm_root_dir") or "/strm")
    root_lock_key = _facade()._strm_root_lock_key(root_dir)

    all_accounts = _facade().list_strm_source_accounts(db)
    if account_ids:
        id_set = {int(i) for i in account_ids}
        selected_ids = [int(a.id) for a in all_accounts if int(a.id) in id_set]
    else:
        selected_ids = [int(a.id) for a in all_accounts]

    # v2.46.2: 若所选账号已全部在后台扫盘中，直接友好返回而非卡住 60s 等待锁超时
    if bool(refresh_first) and selected_ids:
        from app.services.drive_account_lsdir_scan import get_running_scan_account_ids

        running_ids = get_running_scan_account_ids()
        if running_ids and all(aid in running_ids for aid in selected_ids):
            return {
                "ok": False,
                "mode": sync_mode,
                "reason": "account_scan_running",
                "message": "所选网盘账号正在后台扫盘中，无需重复点击继续（可在实时进度条查看或先安全暂停）",
            }

    eff_interval: float | None = None
    if request_interval_sec is not None:
        eff_interval = round(max(0.2, min(30.0, float(request_interval_sec))), 2)
    eff_concurrency = max(1, min(4, int(max_concurrency or 2)))

    job_id = uuid.uuid4().hex[:16]
    cancel_event = threading.Event()
    now_iso = _now_utc_z()
    job_record: dict[str, Any] = {
        "job_id": job_id,
        "root_lock_key": root_lock_key,
        "status": "running",
        "finished": False,
        "paused": False,
        "pause_requested": False,
        "mode": sync_mode,
        "dry_run": bool(dry_run),
        "prune_orphans": bool(prune_orphans) if sync_mode == "full" else False,
        "refresh_first": bool(refresh_first),
        "account_ids": selected_ids,
        "request_interval_sec": eff_interval,
        "max_concurrency": eff_concurrency,
        "skip_static_if_cached": (sync_mode == "incremental") if skip_static_if_cached is None else bool(skip_static_if_cached),
        "stage": "init",
        "percent": 1,
        "accounts_total": len(selected_ids),
        "accounts_done": 0,
        "current_account": "",
        "current_path": "",
        "scanned_dirs": 0,
        "pending_dirs": 0,
        "cached_items": 0,
        "current_rps": 0.0,
        "rate_limited_events": 0,
        "resumed_from_checkpoint": False,
        "write_done": 0,
        "write_total": 0,
        "message": f"正在启动 STRM {'全量同步' if sync_mode == 'full' else '增量同步'}...",
        "error": None,
        "result": None,
        "started_at": now_iso,
        "updated_at": now_iso,
        "finished_at": None,
        "_started_mono": time.monotonic(),
        "_finished_mono": 0.0,
    }
    # 原子临界区：同一次持锁内完成运行态检查、根锁预占与作业登记，消除 TOCTOU
    with _STRM_SYNC_JOBS_LOCK:
        with _facade()._strm_sync_guard_lock:
            for existing in _STRM_SYNC_JOBS.values():
                if not existing.get("finished") and str(existing.get("root_lock_key") or root_lock_key) == root_lock_key:
                    return {
                        "ok": True,
                        "reused": True,
                        "async": True,
                        **_public_strm_sync_job(existing),
                    }
            if root_lock_key in _facade()._active_strm_sync_keys:
                return {
                    "ok": False,
                    "mode": sync_mode,
                    "reason": "sync_already_running",
                    "message": "已有 STRM 同步任务正在运行，请稍后再试",
                }
            _facade()._active_strm_sync_keys.add(root_lock_key)
            _STRM_SYNC_JOBS[job_id] = job_record
            _STRM_SYNC_CANCEL_EVENTS[job_id] = cancel_event
            _prune_old_strm_sync_jobs_locked()

    def _runner(ctx: JobContext) -> None:
        def _on_progress(payload: dict[str, Any]) -> None:
            if isinstance(payload, dict):
                _update_strm_sync_job(job_id, **payload)
                ctx.heartbeat.beat(
                    str(payload.get("stage") or "sync"),
                    progress=str(payload.get("message") or ""),
                    done=payload.get("write_done"),
                    total=payload.get("write_total"),
                )

        try:
            with SessionLocal() as bg_db:
                res = _facade().run_strm_sync(
                    bg_db,
                    request=None,
                    mode=sync_mode,
                    account_ids=selected_ids or None,
                    dry_run=bool(dry_run),
                    prune_orphans=bool(prune_orphans),
                    refresh_first=bool(refresh_first),
                    include_staging=bool(include_staging),
                    trigger=trigger,
                    request_interval_sec=eff_interval,
                    max_concurrency=eff_concurrency,
                    skip_static_if_cached=skip_static_if_cached,
                    progress_cb=_on_progress,
                    cancel_event=cancel_event,
                    _lock_preacquired=True,
                )
                bg_db.commit()
            is_paused = bool(res.get("paused"))
            ok = bool(res.get("ok"))
            final_msg = str(res.get("message") or ("已暂停" if is_paused else ("同步完成" if ok else "同步失败")))
            _update_strm_sync_job(
                job_id,
                status="paused" if is_paused else ("success" if ok else "failed"),
                finished=True,
                paused=is_paused,
                stage="paused" if is_paused else "done",
                percent=job_record.get("percent", 0) if is_paused else (100 if ok else job_record.get("percent", 0)),
                scanned_dirs=int(res.get("scanned_dirs", job_record.get("scanned_dirs", 0)) or 0),
                pending_dirs=int(res.get("pending_dirs", 0) or 0),
                cached_items=int(res.get("scanned_files", job_record.get("cached_items", 0)) or 0),
                message=final_msg,
                error=None if (ok or is_paused) else str(res.get("message") or "同步失败"),
                result=res,
                finished_at=_now_utc_z(),
            )
            if is_paused:
                ctx.finish(status="paused", stage="paused", message=final_msg, result=res)
            elif not ok:
                ctx.finish(
                    status="failed",
                    stage="done",
                    message=final_msg,
                    error=str(res.get("message") or "同步失败")[:500],
                    result=res,
                )
        except Exception as exc:
            logger.exception("async strm sync job failed job_id=%s", job_id)
            _update_strm_sync_job(
                job_id,
                status="failed",
                finished=True,
                stage="done",
                message=f"同步异常：{exc}",
                error=str(exc),
                finished_at=_now_utc_z(),
            )
            raise
        finally:
            with _facade()._strm_sync_guard_lock:
                _facade()._active_strm_sync_keys.discard(root_lock_key)

    def _on_queued_cancel() -> None:
        with _STRM_SYNC_JOBS_LOCK:
            with _facade()._strm_sync_guard_lock:
                _facade()._active_strm_sync_keys.discard(root_lock_key)
            job = _STRM_SYNC_JOBS.get(job_id)
            if job is not None and not job.get("finished"):
                now_iso = _now_utc_z()
                job.update(
                    status="cancelled",
                    finished=True,
                    stage="cancelled",
                    message="STRM 同步任务在排队阶段已取消",
                    finished_at=now_iso,
                    updated_at=now_iso,
                    _finished_mono=time.monotonic(),
                )

    try:
        background_job_manager.submit(
            "strm_sync",
            _runner,
            name=f"STRM {'全量' if sync_mode == 'full' else '增量'}同步",
            max_concurrency=2,
            job_id=job_id,
            cancel_event=cancel_event,
            on_cancel=_on_queued_cancel,
            stoppable=True,
        )
    except Exception as exc:
        with _STRM_SYNC_JOBS_LOCK:
            with _facade()._strm_sync_guard_lock:
                _facade()._active_strm_sync_keys.discard(root_lock_key)
                _STRM_SYNC_JOBS.pop(job_id, None)
                _STRM_SYNC_CANCEL_EVENTS.pop(job_id, None)
        raise exc
    return {"ok": True, "async": True, **get_strm_sync_job(job_id)}
