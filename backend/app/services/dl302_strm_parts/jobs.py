"""后台异步 STRM 全量/增量同步作业管理器（进度条、安全暂停与断点列表）。"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import math
import threading
import time
from typing import Any
import uuid

from fastapi import Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.strm_sync_state import StrmSyncState
from app.services.background_jobs import BackgroundJobExecutorProxy, JobContext, background_job_manager

logger = logging.getLogger(__name__)


def _facade():
    from app.services import dl302_strm

    return dl302_strm

_STRM_SYNC_JOBS_LOCK = threading.Lock()
_STRM_SYNC_JOBS: dict[str, dict[str, Any]] = {}
_STRM_SYNC_CANCEL_EVENTS: dict[str, threading.Event] = {}
# 配置变更触发的 0-API 存量 .strm 重写单飞协调锁（锁序约定：先持本锁再持 _STRM_SYNC_JOBS_LOCK）
_CONFIG_REBUILD_JOB_LOCK = threading.Lock()
_ACTIVE_CONFIG_REBUILD_JOB_ID: str | None = None
_ACTIVE_CONFIG_REBUILD_PENDING = False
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
    config = _facade().load_effective_strm_config(db)
    items: list[dict[str, Any]] = []
    for acc in _facade().list_strm_source_accounts(db):
        if not _facade().list_account_strm_sources(config, acc):
            continue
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


def _format_duration_cn(seconds: int) -> str:
    sec = max(1, int(round(seconds)))
    if sec < 60:
        return f"{sec} 秒"
    mins, rem = divmod(sec, 60)
    if mins < 60:
        return f"{mins} 分 {rem} 秒" if rem >= 5 else f"{mins} 分钟"
    hours, rem_m = divmod(mins, 60)
    return f"{hours} 小时 {rem_m} 分" if rem_m > 0 else f"{hours} 小时"


def _format_eta_range_cn(min_sec: int, max_sec: int) -> str:
    lo = max(1, int(round(min_sec)))
    hi = max(lo, int(round(max_sec)))
    if hi - lo <= 5 or hi <= 15:
        return f"约 {_format_duration_cn(max(lo, (lo + hi) // 2))}"
    if lo < 60 and hi < 60:
        return f"约 {lo}–{hi} 秒"
    if lo >= 60 and hi < 3600:
        lo_m = max(1, lo // 60)
        hi_m = max(lo_m + 1, int(math.ceil(hi / 60)))
        return f"约 {lo_m}–{hi_m} 分钟"
    return f"约 {_format_duration_cn(lo)} – {_format_duration_cn(hi)}"


def estimate_full_sync_eta(
    db: Session,
    *,
    accounts: list[Any],
    checkpoints: list[dict[str, Any]],
) -> dict[str, Any]:
    """估算全量 STRM 同步耗时（零云盘 API，纯本地缓存/断点/网盘限流模型；无缓存首次冷扫给透明参考档位）。"""
    from app.services.lsdir_engine.profiles import get_drive_scan_profile, normalize_drive_type_key

    config = _facade().load_effective_strm_config(db)
    root_dir = str(config.get("strm_root_dir") or "/strm")[:255]
    state_row = (
        db.execute(
            select(StrmSyncState).where(
                StrmSyncState.account_id == 0,
                StrmSyncState.root_dir == root_dir,
            )
        )
        .scalars()
        .first()
    )
    is_first_full = bool(state_row is None or state_row.last_full_at is None)

    if not accounts:
        return {
            "is_first_full": is_first_full,
            "account_count": 0,
            "cached_files": 0,
            "cached_dirs": 0,
            "pending_checkpoint_dirs": 0,
            "fast_scan_accounts": 0,
            "estimated_min_sec": None,
            "estimated_max_sec": None,
            "basis": "no_accounts",
            "summary_text": "暂无已启用 STRM 网盘账号",
        }

    acc_ids = [int(a.id) for a in accounts]
    file_counts: dict[int, int] = {aid: 0 for aid in acc_ids}
    dir_counts: dict[int, int] = {aid: 0 for aid in acc_ids}
    try:
        rows = db.execute(
            select(
                DriveAccountLsdirCache.account_id,
                DriveAccountLsdirCache.is_dir,
                func.count(DriveAccountLsdirCache.id),
            )
            .where(DriveAccountLsdirCache.account_id.in_(acc_ids))
            .group_by(DriveAccountLsdirCache.account_id, DriveAccountLsdirCache.is_dir)
        ).all()
        for aid_raw, is_dir_flag, cnt in rows:
            aid = int(aid_raw or 0)
            if bool(is_dir_flag):
                dir_counts[aid] = int(cnt or 0)
            else:
                file_counts[aid] = int(cnt or 0)
    except Exception as exc:
        logger.debug("estimate_full_sync_eta cache stats failed err=%s", exc)

    cp_pending_by_acc: dict[int, int] = {}
    for cp in checkpoints or []:
        aid = int(cp.get("account_id") or 0)
        if aid in file_counts:
            cp_pending_by_acc[aid] = cp_pending_by_acc.get(aid, 0) + max(0, int(cp.get("pending_dirs") or 0))

    total_files = sum(file_counts.values())
    total_dirs = sum(dir_counts.values())
    total_cp_pending = sum(cp_pending_by_acc.values())
    fast_drives = {"115", "baidu"}
    fast_scan_accounts = 0

    per_acc_secs: list[float] = []
    for acc in accounts:
        aid = int(acc.id)
        dtype = normalize_drive_type_key(getattr(acc, "drive_type", None))
        prof = get_drive_scan_profile(dtype)
        is_fast = dtype in fast_drives
        if is_fast:
            fast_scan_accounts += 1
        rps = max(0.3, float(getattr(prof, "default_rps", 1.0) or 1.0))
        conc = max(1, int(getattr(prof, "default_concurrency", 1) or 1))
        page_sz = max(200, int(getattr(prof, "page_size_hint", 1000) or 1000))

        cp_p = cp_pending_by_acc.get(aid, 0)
        f_cnt = file_counts.get(aid, 0)
        d_cnt = dir_counts.get(aid, 0)
        if cp_p > 0:
            scan_s = cp_p / max(0.35, rps * (1.0 if is_fast else min(2, conc)))
        elif f_cnt > 0 or d_cnt > 0:
            if is_fast:
                pages = max(1, math.ceil(max(1, f_cnt) / page_sz))
                scan_s = (pages / rps) + min(20.0, d_cnt * 0.02)
            else:
                scan_s = max(1, d_cnt) / max(0.35, rps * min(2, conc))
        else:
            scan_s = 0.0
        per_acc_secs.append(scan_s)

    if total_cp_pending > 0:
        # 多账号默认 2 并发扫盘，取串行折半与最慢单盘的较大值
        parallel_scan = max(max(per_acc_secs, default=0.0), sum(per_acc_secs) / min(2, len(accounts)))
        write_s = max(0.5, (total_files + total_cp_pending * 12) / 3500.0)
        base = max(3.0, parallel_scan + write_s)
        lo, hi = max(2, int(round(base * 0.75))), max(5, int(round(base * 1.45)))
        return {
            "is_first_full": is_first_full,
            "account_count": len(accounts),
            "cached_files": total_files,
            "cached_dirs": total_dirs,
            "pending_checkpoint_dirs": total_cp_pending,
            "fast_scan_accounts": fast_scan_accounts,
            "estimated_min_sec": lo,
            "estimated_max_sec": hi,
            "basis": "checkpoint",
            "summary_text": f"预计续扫耗时：{_format_eta_range_cn(lo, hi)}（剩余 {total_cp_pending} 个待扫目录）",
        }

    if total_files > 0 or total_dirs > 0:
        parallel_scan = max(max(per_acc_secs, default=0.0), sum(per_acc_secs) / min(2, len(accounts)))
        write_s = max(0.5, total_files / 3500.0)
        base = max(3.0, parallel_scan + write_s)
        lo, hi = max(2, int(round(base * 0.75))), max(5, int(round(base * 1.5)))
        label_prefix = "预计首次全量耗时" if is_first_full else "预计全量同步耗时"
        return {
            "is_first_full": is_first_full,
            "account_count": len(accounts),
            "cached_files": total_files,
            "cached_dirs": total_dirs,
            "pending_checkpoint_dirs": 0,
            "fast_scan_accounts": fast_scan_accounts,
            "estimated_min_sec": lo,
            "estimated_max_sec": hi,
            "basis": "cached_history",
            "summary_text": f"{label_prefix}：{_format_eta_range_cn(lo, hi)}（按 {len(accounts)} 个网盘 · {total_files} 项缓存估算）",
        }

    # 全新首次冷库（本地尚无缓存记录）：按网盘协议实测档位给透明参考，启动后切换实时动态倒计时
    if fast_scan_accounts == len(accounts):
        cold_text = "首次全量参考耗时：115/百度扁平快扫万级约 15–30 秒、十万级约 2–4 分钟（启动后实时估算剩余时间）"
    elif fast_scan_accounts > 0:
        cold_text = "首次全量参考耗时：115/百度万级约 15–30 秒，其余目录扫盘约 1–2 目录/秒（启动后实时估算剩余时间）"
    else:
        cold_text = "首次全量参考耗时：按目录逐层防风控扫盘约 1–2 目录/秒，落盘约 3000+ 文件/秒（启动后实时估算剩余时间）"
    return {
        "is_first_full": is_first_full,
        "account_count": len(accounts),
        "cached_files": 0,
        "cached_dirs": 0,
        "pending_checkpoint_dirs": 0,
        "fast_scan_accounts": fast_scan_accounts,
        "estimated_min_sec": None,
        "estimated_max_sec": None,
        "basis": "cold_no_cache",
        "summary_text": cold_text,
    }


def get_active_strm_sync_job(db: Session) -> dict[str, Any]:
    """返回当前正在运行或最近一次的后台 STRM 同步任务、可续扫断点列表、全量耗时估算及已启用账号清单。"""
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

    config = _facade().load_effective_strm_config(db)
    source_accounts = [
        a for a in _facade().list_strm_source_accounts(db)
        if _facade().list_account_strm_sources(config, a)
    ]
    checkpoints = list_strm_scan_checkpoints(db)
    accounts_meta = [
        {
            "id": int(a.id),
            "name": str(a.name or f"#{a.id}"),
            "drive_type": str(a.drive_type or ""),
        }
        for a in source_accounts
    ]
    return {
        "ok": True,
        "active_job": active,
        "latest_job": latest,
        "checkpoints": checkpoints,
        "running_scans": list_running_strm_background_scans(db),
        "accounts": accounts_meta,
        "full_sync_estimate": estimate_full_sync_eta(db, accounts=source_accounts, checkpoints=checkpoints),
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
    force_empty_overwrite: bool = False,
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
            "message": "STRM 已被环境变量 STRM_ENABLED=0 应急关闭",
        }
    root_dir = str(config.get("strm_root_dir") or "/strm")
    root_lock_key = _facade()._strm_root_lock_key(root_dir)
    # 已有同 root 同步运行中时优先复用/互斥拦截（只读不写库）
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

    all_accounts = _facade().list_strm_source_accounts(db)
    if account_ids:
        id_set = {int(i) for i in account_ids}
        selected_accounts = [a for a in all_accounts if int(a.id) in id_set]
    else:
        selected_accounts = list(all_accounts)

    # 仅保留已配置默认媒体库/STRM 扫描目录的账号；未填目录的纯播放号自动跳过，绝不扫根目录 "/"
    ready_accounts = [
        a for a in selected_accounts
        if _facade().list_account_strm_sources(config, a, include_staging=bool(include_staging))
    ]
    selected_ids = [int(a.id) for a in ready_accounts]
    runner_account_ids = list(selected_ids) if account_ids else None

    # 前置校验扫描路径（不空跑 0 文件任务，且不在缺路径/0 账号/dry_run 时提前落盘前缀 URL）
    has_ready_accounts = bool(ready_accounts)
    if selected_accounts and not has_ready_accounts:
        return {
            "ok": False,
            "mode": sync_mode,
            "reason": "no_scan_path",
            "message": "所选网盘账号均未配置默认媒体库/STRM 扫描路径（纯播放号自动跳过），请先前往「网盘账号」配置扫描目录",
        }
    if not selected_accounts and bool(refresh_first):
        return {
            "ok": False,
            "mode": sync_mode,
            "reason": "no_scan_path",
            "message": "当前没有已启用的网盘账号，请先前往「网盘账号」绑定网盘并配置 STRM 扫描路径",
        }

    allow_persist_prefix = bool(has_ready_accounts and not dry_run)
    # R-M1: 首次预演（dry_run=True 且已配扫描路径、库内前缀仍空）允许用内存派生前缀而不写库，并透传给后台 _runner
    derived_preview_prefix = (
        str(_facade().derive_request_prefix_url(request) or "").strip()
        if (dry_run and has_ready_accounts)
        else ""
    )
    prefix_url = (
        _facade().ensure_strm_prefix_url(db, request, persist_if_empty=allow_persist_prefix)
        or str(config.get("strm_prefix_url") or "").strip()
        or derived_preview_prefix
    )
    if not prefix_url:
        return {
            "ok": False,
            "mode": sync_mode,
            "reason": "no_prefix_url",
            "message": "STRM 前缀 URL 为空，无法同步",
        }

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
        "eta_seconds": None,
        "eta_basis": "",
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

        res: dict[str, Any] | None = None
        try:
            with SessionLocal() as bg_db:
                res = _facade().run_strm_sync(
                    bg_db,
                    request=None,
                    mode=sync_mode,
                    account_ids=runner_account_ids,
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
                    preview_prefix_url=prefix_url,
                    force_empty_overwrite=bool(force_empty_overwrite),
                )
                bg_db.commit()
            is_paused = bool(res.get("paused"))
            ok = bool(res.get("ok"))
            cliff_frozen_cnt = int(res.get("cliff_frozen_dirs") or 0)
            partial = cliff_frozen_cnt or res.get("failed_dirs") or res.get("skipped_os_errors")
            final_msg = str(res.get("message") or ("已暂停" if is_paused else ("同步完成" if ok else "同步失败")))
            _update_strm_sync_job(
                job_id,
                status="paused" if is_paused else ("partial" if partial else ("success" if ok else "failed")),
                finished=True,
                paused=is_paused,
                stage="paused" if is_paused else ("cliff_frozen" if cliff_frozen_cnt > 0 else "done"),
                percent=job_record.get("percent", 0) if is_paused else (100 if ok else job_record.get("percent", 0)),
                scanned_dirs=int(res.get("scanned_dirs", job_record.get("scanned_dirs", 0)) or 0),
                pending_dirs=int(res.get("pending_dirs", 0) or 0),
                cached_items=int(res.get("scanned_files", job_record.get("cached_items", 0)) or 0),
                eta_seconds=0 if (ok and not is_paused) else None,
                eta_basis="done" if (ok and not is_paused) else "",
                message=final_msg,
                error=None if (ok or is_paused) else str(res.get("message") or "同步失败"),
                result=res,
                finished_at=_now_utc_z(),
            )
            if is_paused:
                ctx.finish(status="paused", stage="paused", message=final_msg, result=res)
            elif not ok and not partial:
                ctx.finish(
                    status="failed",
                    stage="done",
                    message=final_msg,
                    error=str(res.get("message") or "同步失败")[:500],
                    result=res,
                )
            elif partial:
                ctx.finish(
                    status="partial",
                    stage="cliff_frozen" if cliff_frozen_cnt else "incomplete",
                    message=final_msg,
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
            _facade()._release_strm_root_lock(
                root_lock_key,
                dispatch_pending=(str((res or {}).get("reason") or "") != "incremental_ops_busy"),
            )

    def _on_queued_cancel() -> None:
        with _STRM_SYNC_JOBS_LOCK:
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
        _facade()._release_strm_root_lock(root_lock_key)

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
            _STRM_SYNC_JOBS.pop(job_id, None)
            _STRM_SYNC_CANCEL_EVENTS.pop(job_id, None)
        _facade()._release_strm_root_lock(root_lock_key)
        raise exc
    return {"ok": True, "async": True, **get_strm_sync_job(job_id)}


def submit_strm_rebuild_job(
    db: Session,
    *,
    trigger: str = "config_update",
    persist_prefix_if_empty: bool = True,
) -> str | None:
    """提交 0-API 后台存量 .strm 重写作业（供 STRM 设置保存后前端展示实时进度条与完成通知，支持快速连改合并重跑）。"""
    global _ACTIVE_CONFIG_REBUILD_JOB_ID, _ACTIVE_CONFIG_REBUILD_PENDING
    from app.db.session import SessionLocal
    from app.services.dl302_strm_parts.streaming_writer import estimate_strm_candidate_count

    cfg = _facade().load_effective_strm_config(db)
    root_lock_key = _facade()._strm_root_lock_key(str(cfg.get("strm_root_dir") or "/strm"))
    accounts = [
        a for a in _facade().list_strm_source_accounts(db)
        if _facade().list_account_strm_sources(cfg, a)
    ]
    if not accounts:
        logger.info(
            "submit_strm_rebuild_job skipped: no enabled account with configured STRM scan path (trigger=%s)",
            trigger,
        )
        return None
    selected_ids = [int(a.id) for a in accounts]
    try:
        est_total = max(0, int(estimate_strm_candidate_count(db, accounts) or 0))
    except Exception as exc:
        logger.debug("submit_strm_rebuild_job estimate candidate count failed err=%s", exc)
        est_total = 0

    now_iso = _now_utc_z()
    with _CONFIG_REBUILD_JOB_LOCK:
        with _STRM_SYNC_JOBS_LOCK:
            if _ACTIVE_CONFIG_REBUILD_JOB_ID:
                existing = _STRM_SYNC_JOBS.get(_ACTIVE_CONFIG_REBUILD_JOB_ID)
                if existing is not None and not existing.get("finished"):
                    _ACTIVE_CONFIG_REBUILD_PENDING = True
                    existing["message"] = "检测到最新 STRM 设置变更，本轮写完后将自动按最新配置补写..."
                    existing["updated_at"] = now_iso
                    return _ACTIVE_CONFIG_REBUILD_JOB_ID

            job_id = f"rb_{uuid.uuid4().hex[:13]}"
            cancel_event = threading.Event()
            job_record: dict[str, Any] = {
                "job_id": job_id,
                "root_lock_key": root_lock_key,
                "status": "running",
                "finished": False,
                "paused": False,
                "pause_requested": False,
                "mode": "rebuild",
                "dry_run": False,
                "prune_orphans": True,
                "refresh_first": False,
                "account_ids": selected_ids,
                "request_interval_sec": None,
                "max_concurrency": 1,
                "skip_static_if_cached": True,
                "stage": "write_files",
                "percent": 5,
                "accounts_total": len(selected_ids),
                "accounts_done": len(selected_ids),
                "current_account": "",
                "current_path": "",
                "scanned_dirs": 0,
                "pending_dirs": 0,
                "cached_items": est_total,
                "current_rps": 0.0,
                "rate_limited_events": 0,
                "resumed_from_checkpoint": False,
                "write_done": 0,
                "write_total": est_total,
                "eta_seconds": None,
                "eta_basis": "",
                "message": (
                    f"正在基于本地缓存 0-API 重写 .strm（预计 {est_total} 个文件）..."
                    if est_total > 0
                    else "正在基于本地缓存 0-API 重写 .strm..."
                ),
                "error": None,
                "result": None,
                "started_at": now_iso,
                "updated_at": now_iso,
                "finished_at": None,
                "_started_mono": time.monotonic(),
                "_finished_mono": 0.0,
            }
            _STRM_SYNC_JOBS[job_id] = job_record
            _STRM_SYNC_CANCEL_EVENTS[job_id] = cancel_event
            _prune_old_strm_sync_jobs_locked()
            _ACTIVE_CONFIG_REBUILD_JOB_ID = job_id
            _ACTIVE_CONFIG_REBUILD_PENDING = False

    def _runner(ctx: JobContext) -> None:
        global _ACTIVE_CONFIG_REBUILD_JOB_ID, _ACTIVE_CONFIG_REBUILD_PENDING
        try:
            while True:
                round_started = time.monotonic()

                def _on_write_progress(done: int, total: int, current_rel: str) -> None:
                    done_i = max(0, int(done or 0))
                    eff_total = max(done_i, int(total or 0), est_total)
                    pct = 96 if eff_total <= 0 else min(98, max(8, int(round(5 + 93 * (done_i / eff_total)))))
                    elapsed = max(0.05, time.monotonic() - round_started)
                    eta_sec: int | None = None
                    eta_basis = ""
                    if done_i >= 200 and eff_total > done_i and elapsed >= 0.25:
                        rate = done_i / elapsed
                        if rate > 0:
                            eta_sec = max(1, int(round((eff_total - done_i) / rate)))
                            eta_basis = "live_write"
                    _update_strm_sync_job(
                        job_id,
                        stage="write_files",
                        percent=pct,
                        write_done=done_i,
                        write_total=eff_total,
                        current_path=str(current_rel or ""),
                        eta_seconds=eta_sec,
                        eta_basis=eta_basis,
                        message=f"正在基于本地缓存 0-API 重写 .strm：{done_i} / {eff_total}（{pct}%）",
                    )
                    ctx.heartbeat.beat(
                        "write_files",
                        progress=f"{done_i}/{eff_total}",
                        done=done_i,
                        total=eff_total,
                    )

                res: dict[str, Any] = {}
                wait_deadline = time.monotonic() + 12.0
                while True:
                    with SessionLocal() as bg_db:
                        res = _facade().rebuild_dl302_strm(
                            bg_db,
                            request=None,
                            trigger=trigger,
                            persist_prefix_if_empty=persist_prefix_if_empty,
                            progress_cb=_on_write_progress,
                        )
                        bg_db.commit()
                    if bool(res.get("ok")) or str(res.get("reason") or "") != "strm_sync_running":
                        break
                    if cancel_event.is_set() or ctx.cancelled:
                        break
                    if time.monotonic() >= wait_deadline:
                        # P1-R4: 同步仍在进行中，登记待同步收尾后自动补写，绝不直接 failed 丢弃配置更新重建
                        eff_rk = _facade()._strm_root_lock_key(str(res.get("strm_root_dir") or root_lock_key))
                        _facade()._queue_pending_rebuild_after_sync(
                            eff_rk,
                            trigger=trigger,
                            persist_prefix_if_empty=persist_prefix_if_empty,
                        )
                        res = {
                            **res,
                            "ok": True,
                            "deferred_after_sync": True,
                            "message": "当前 STRM 目录正在同步中，已排队待同步完成后自动按最新配置补写 .strm",
                        }
                        break
                    _update_strm_sync_job(
                        job_id,
                        stage="waiting_lock",
                        message="当前 STRM 目录正在同步中，等待前序任务释放目录锁后自动按最新配置补写...",
                    )
                    cancel_event.wait(0.25)

                ok = bool(res.get("ok"))
                total_files = int(res.get("total_files", res.get("generated_files", 0)) or 0)
                added = int(res.get("added_files", 0) or 0)
                updated = int(res.get("updated_files", 0) or 0)
                removed = int(res.get("removed_files", 0) or 0)
                unchanged = int(res.get("unchanged_files", 0) or 0)
                dur_ms = int(res.get("write_duration_ms", 0) or 0)
                dur_text = f"{dur_ms / 1000:.1f} 秒" if dur_ms >= 1000 else f"{max(1, dur_ms)} ms"
                empty_cnt = len(list(res.get("empty_cache_accounts") or []))
                if ok and bool(res.get("deferred_after_sync")):
                    final_msg = str(
                        res.get("message")
                        or "当前 STRM 目录正在同步中，已排队待同步完成后自动按最新配置补写 .strm"
                    )
                elif ok:
                    final_msg = (
                        f"存量 .strm 重写完成：共 {total_files} 个"
                        f"（新增 {added} / 更新 {updated} / 删除 {removed} / 未变 {unchanged}，耗时 {dur_text}）"
                    )
                    if empty_cnt > 0:
                        final_msg += f"；另有 {empty_cnt} 个网盘缓存为 0 未参与"
                else:
                    final_msg = str(res.get("message") or "存量 .strm 重写未完成")

                with _CONFIG_REBUILD_JOB_LOCK:
                    if _ACTIVE_CONFIG_REBUILD_PENDING:
                        _ACTIVE_CONFIG_REBUILD_PENDING = False
                        with _STRM_SYNC_JOBS_LOCK:
                            job = _STRM_SYNC_JOBS.get(job_id)
                            if job is not None:
                                job.update(
                                    stage="write_files",
                                    percent=10,
                                    write_done=0,
                                    eta_seconds=None,
                                    eta_basis="",
                                    message="检测到配置再次更新，正在按最新设置补写存量 .strm...",
                                    updated_at=_now_utc_z(),
                                )
                        continue

                    with _STRM_SYNC_JOBS_LOCK:
                        job = _STRM_SYNC_JOBS.get(job_id)
                        if job is not None:
                            done_iso = _now_utc_z()
                            job.update(
                                status="success" if ok else "failed",
                                finished=True,
                                paused=False,
                                stage="done",
                                percent=100 if ok else job.get("percent", 0),
                                write_done=total_files,
                                write_total=max(total_files, est_total),
                                eta_seconds=0 if ok else None,
                                eta_basis="done" if ok else "",
                                message=final_msg,
                                error=None if ok else str(res.get("message") or "重写失败"),
                                result=res,
                                finished_at=done_iso,
                                updated_at=done_iso,
                                _finished_mono=time.monotonic(),
                            )
                    if _ACTIVE_CONFIG_REBUILD_JOB_ID == job_id:
                        _ACTIVE_CONFIG_REBUILD_JOB_ID = None
                    break

            if not ok:
                ctx.finish(
                    status="failed",
                    stage="done",
                    message=final_msg,
                    error=str(res.get("message") or "重写失败")[:500],
                    result=res,
                )
        except Exception as exc:
            logger.exception("async strm config rebuild job failed job_id=%s", job_id)
            with _CONFIG_REBUILD_JOB_LOCK:
                with _STRM_SYNC_JOBS_LOCK:
                    job = _STRM_SYNC_JOBS.get(job_id)
                    if job is not None:
                        fail_iso = _now_utc_z()
                        job.update(
                            status="failed",
                            finished=True,
                            stage="done",
                            message=f"重写异常：{exc}",
                            error=str(exc),
                            finished_at=fail_iso,
                            updated_at=fail_iso,
                            _finished_mono=time.monotonic(),
                        )
                if _ACTIVE_CONFIG_REBUILD_JOB_ID == job_id:
                    _ACTIVE_CONFIG_REBUILD_JOB_ID = None
                    _ACTIVE_CONFIG_REBUILD_PENDING = False
            raise

    def _on_queued_cancel() -> None:
        global _ACTIVE_CONFIG_REBUILD_JOB_ID, _ACTIVE_CONFIG_REBUILD_PENDING
        with _CONFIG_REBUILD_JOB_LOCK:
            with _STRM_SYNC_JOBS_LOCK:
                job = _STRM_SYNC_JOBS.get(job_id)
                if job is not None and not job.get("finished"):
                    cancel_iso = _now_utc_z()
                    job.update(
                        status="cancelled",
                        finished=True,
                        stage="cancelled",
                        message="存量 .strm 重写任务在排队阶段已取消",
                        finished_at=cancel_iso,
                        updated_at=cancel_iso,
                        _finished_mono=time.monotonic(),
                    )
            if _ACTIVE_CONFIG_REBUILD_JOB_ID == job_id:
                _ACTIVE_CONFIG_REBUILD_JOB_ID = None
                _ACTIVE_CONFIG_REBUILD_PENDING = False

    try:
        background_job_manager.submit(
            "strm_sync",
            _runner,
            name="STRM 配置变更 0-API 重写",
            max_concurrency=2,
            job_id=job_id,
            cancel_event=cancel_event,
            on_cancel=_on_queued_cancel,
            stoppable=False,
        )
    except Exception:
        with _CONFIG_REBUILD_JOB_LOCK:
            with _STRM_SYNC_JOBS_LOCK:
                _STRM_SYNC_JOBS.pop(job_id, None)
                _STRM_SYNC_CANCEL_EVENTS.pop(job_id, None)
            if _ACTIVE_CONFIG_REBUILD_JOB_ID == job_id:
                _ACTIVE_CONFIG_REBUILD_JOB_ID = None
                _ACTIVE_CONFIG_REBUILD_PENDING = False
        raise
    return job_id
