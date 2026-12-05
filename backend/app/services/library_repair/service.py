"""F-062 库内重整服务（预览 / 执行 / 批次历史 / 回滚 / 状态锁）。

安全红线：
1. 仅在指定 root 子树内操作，越界直接拒绝；
2. 绝不覆盖、绝不删除云盘媒体文件（目标冲突一律标记 conflict 跳过）；
3. needs_confirm / conflict 默认跳过，必须用户显式勾选才执行；
4. 单次上限默认 200 文件，超限需显式 force=True；
5. 同 root 运行互斥锁；
6. 每条文件操作完成后独立提交，收尾可选全量重建 STRM（prune_orphans=True）与刷新媒体库。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import logging
import os
import posixpath
import random
import re
import threading
import time
from typing import Any, Callable
import uuid

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from app.models.drive_account import DriveAccount
from app.models.operation_log import OperationLog
from app.services import operation_logs
from app.services.monitor_organize import applier, classify, identify, naming, scanner

logger = logging.getLogger(__name__)

_REPAIR_LOCK = threading.Lock()
_ACTIVE_ROOTS: dict[str, dict[str, Any]] = {}
# 有界后台线程池：避免大批量库内重整长期阻塞 FastAPI 请求线程或无限并发打爆网盘
_REPAIR_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="library-repair")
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
        from app.models.system_config import SystemConfig

        with SessionLocal() as db:
            row = db.execute(
                select(SystemConfig).where(SystemConfig.config_key == _REPAIR_JOBS_CONFIG_KEY)
            ).scalars().first()
            encoded = json.dumps(payload, ensure_ascii=False)
            if row is None:
                db.add(SystemConfig(config_key=_REPAIR_JOBS_CONFIG_KEY, config_json=encoded))
            else:
                row.config_json = encoded
            db.commit()
    except Exception as exc:
        logger.debug("persist library_repair_jobs_state skipped: %s", exc)


def recover_library_repair_jobs_on_startup(*, mark_running_interrupted: bool = True) -> int:
    """启动或首次查询时从 SystemConfig 加载历史作业；把上次进程遗留的 running 标记为 interrupted。"""
    global _REPAIR_JOBS_LOADED_FROM_DB
    recovered = 0
    try:
        from app.db.session import SessionLocal
        from app.models.system_config import SystemConfig

        with SessionLocal() as db:
            row = db.execute(
                select(SystemConfig).where(SystemConfig.config_key == _REPAIR_JOBS_CONFIG_KEY)
            ).scalars().first()
            raw_text = str(getattr(row, "config_json", "") or "").strip() if row is not None else ""
    except Exception as exc:
        logger.debug("recover_library_repair_jobs_on_startup read skipped: %s", exc)
        raw_text = ""

    items: list[dict[str, Any]] = []
    if raw_text:
        try:
            parsed = json.loads(raw_text)
            if isinstance(parsed, list):
                items = [it for it in parsed if isinstance(it, dict) and it.get("job_id")]
        except Exception as exc:
            logger.warning("library_repair_jobs_state JSON 解析失败: %s", exc)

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
    """服务退出时优雅停止库内重整后台线程池并通知运行中任务取消。"""
    with _REPAIR_LOCK:
        for ev in _REPAIR_CANCEL_EVENTS.values():
            ev.set()
    _persist_repair_jobs_snapshot(force=True)
    _REPAIR_EXECUTOR.shutdown(wait=wait, cancel_futures=True)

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
        return _serialize_repair_job(job, include_result=False)


def _norm_root(path: str | None) -> str:
    cleaned = str(path or "/媒体库").strip().replace("\\", "/")
    if not cleaned:
        return "/媒体库"
    return "/" + cleaned.strip("/") if cleaned != "/" else "/"


def _normalize_optional_target_dir(target_dir: str | None) -> str | None:
    """校验可选自定义移动目标目录：留空返 None，非空必须为绝对路径且禁止包含 `..` 路径穿越。"""
    raw = str(target_dir or "").strip().replace("\\", "/")
    if not raw:
        return None
    from app.core.errors import bad_request

    if not raw.startswith("/") or any(part == ".." for part in raw.split("/")):
        raise bad_request(
            "LIBRARY_REPAIR_INVALID_TARGET_DIR",
            f"目标目录路径不合法：{raw}（必须以 / 开头且不能包含 ..）",
        )
    norm = _norm_root(raw)
    if norm == "/":
        raise bad_request("LIBRARY_REPAIR_INVALID_TARGET_DIR", "目标目录不能直接设置为网盘根目录 /")
    return norm


def _is_within_root(path: str, root: str) -> bool:
    p = _norm_root(path)
    r = _norm_root(root)
    if r == "/":
        return p.startswith("/")
    return p == r or p.startswith(r + "/")


def _pick_account_and_adapter(db: Session, account_id: int | None = None, account_name: str | None = None) -> tuple[DriveAccount, Any]:
    from app.core.errors import bad_request, not_found
    from app.extensions.adapters.adapter_factory import AdapterFactory
    from app.extensions.runtime.adapter_registry import AdapterRegistry

    account: DriveAccount | None = None
    if account_id:
        account = db.get(DriveAccount, int(account_id))
    elif account_name:
        account = db.scalars(select(DriveAccount).where(DriveAccount.name == str(account_name).strip())).first()
    else:
        account = db.scalars(
            select(DriveAccount)
            .where(DriveAccount.enabled.is_(True))
            .order_by(DriveAccount.is_default.desc(), DriveAccount.id.asc())
        ).first()
    if account is None:
        raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "未找到可用的网盘账号")

    cfg = AdapterRegistry.parse_config_json(account.drive_type, account.config_json, account.cookie)
    cookie = AdapterRegistry.serialize_config(account.drive_type, cfg)
    adapter = AdapterFactory.create_adapter(account.drive_type, cookie, config=cfg, account_name=account.name)
    if adapter is None:
        raise bad_request("ADAPTER_UNAVAILABLE", f"账号「{account.name}」驱动实例创建失败")
    if not getattr(adapter, "is_active", False):
        if not adapter.init():
            err = str(getattr(adapter, "last_init_error", "") or "驱动初始化失败")
            raise bad_request("ADAPTER_INIT_FAILED", f"账号「{account.name}」初始化失败：{err}")
    return account, adapter


def _scan_remote_video_files(
    adapter: Any,
    scan_root: str,
    *,
    max_items: int = 200,
    exts: tuple[str, ...] = scanner.DEFAULT_VIDEO_EXTS,
    progress_cb: Callable[[int, int, str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> list[dict[str, Any]]:
    """逐层 ls_dir 扫描库内视频文件（不依赖 path_to_fid 解析新路径）。"""
    root_norm = _norm_root(scan_root)
    root_fid = applier.resolve_fid_with_fallback(adapter, root_norm)
    if not root_fid:
        return []

    found: list[dict[str, Any]] = []
    queue: list[tuple[str, str]] = [(root_fid, root_norm)]
    visited_fids: set[str] = set()
    scanned_dirs = 0
    while queue and len(found) < max_items:
        if cancel_event is not None and cancel_event.is_set():
            raise _LibraryRepairCancelled("扫描阶段已取消")
        cur_fid, cur_path = queue.pop(0)
        if cur_fid in visited_fids:
            continue
        visited_fids.add(cur_fid)
        scanned_dirs += 1
        if callable(progress_cb):
            progress_cb(scanned_dirs, len(found), cur_path)
        for entry in applier._list_entries(adapter, cur_fid):
            name = applier._entry_name(entry)
            fid = str(entry.get("fid") or entry.get("fs_id") or entry.get("file_id") or entry.get("id") or "").strip()
            if not name or not fid:
                continue
            full_path = applier.norm_join(cur_path, name)
            if applier._entry_is_dir(entry):
                queue.append((fid, full_path))
                continue
            # R2-40: scanner.is_video_name 需要显式传入 exts 扩展名集合
            if not scanner.is_video_name(name, exts):
                continue
            rel_path = full_path[len(root_norm) :].lstrip("/") if full_path.startswith(root_norm) else name
            parent_rel = posixpath.dirname(rel_path) if "/" in rel_path else ""
            found.append(
                {
                    "fid": fid,
                    "name": name,
                    "full_path": full_path,
                    "parent_path": cur_path,
                    "parent_fid": cur_fid,
                    "rel_path": rel_path,
                    "parent_rel": parent_rel,
                    "size": applier._entry_size(entry),
                }
            )
            if len(found) >= max_items:
                break
    return found


def _refresh_cache_and_rebuild_strm(
    db: Session,
    *,
    account_id: int | None,
    root_norm: str,
    extra_refresh_dirs: list[str] | None = None,
    trigger: str,
    adapter_override: Any = None,
) -> dict[str, Any]:
    """R2-60: 重整/回滚提交事务后，先刷新目标网盘 lsdir 缓存（含自定义目标目录子树）再调用 rebuild_dl302_strm。"""
    from app.services.dl302_strm import rebuild_dl302_strm

    db.commit()
    cache_refreshed = False
    cache_refresh_error: str | None = None
    refresh_targets: list[str] = [root_norm]
    for d in extra_refresh_dirs or []:
        nd = _norm_root(d)
        if nd and nd not in refresh_targets and not any(_is_within_root(nd, existing) for existing in refresh_targets):
            refresh_targets.append(nd)
    if adapter_override is None and account_id and int(account_id) > 0:
        try:
            from app.services.drive_account_lsdir_scan import refresh_drive_account_lsdir_paths

            for dir_to_refresh in refresh_targets:
                refresh_drive_account_lsdir_paths(
                    int(account_id),
                    savepath=dir_to_refresh,
                    relative_dir_paths=None,
                    source=trigger,
                    recursive_savepath=True,
                    allow_static_path_rescan=True,
                    include_static_base=False,
                    wait_if_busy=True,
                    max_wait_seconds=60.0,
                    trigger_strm=False,
                )
            cache_refreshed = True
            db.expire_all()
        except Exception as exc:
            cache_refresh_error = str(exc)
            logger.warning("library_repair(%s) lsdir cache refresh failed: %s", trigger, exc)

    strm_res = rebuild_dl302_strm(db, trigger=trigger)
    if isinstance(strm_res, dict):
        added = int(strm_res.get("added_files") or 0)
        updated = int(strm_res.get("updated_files") or 0)
        removed = int(strm_res.get("removed_files") or 0)
        unchanged = int(strm_res.get("unchanged_files") or 0)
        strm_res.setdefault("total_files", int(strm_res.get("generated_files") or 0))
        strm_res.setdefault("added", added)
        strm_res.setdefault("updated", updated)
        strm_res.setdefault("removed", removed)
        strm_res.setdefault("unchanged", unchanged)
        strm_res.setdefault("generated", added + updated)
        strm_res["cache_refreshed"] = cache_refreshed
        if cache_refresh_error:
            strm_res["cache_refresh_error"] = cache_refresh_error
    return strm_res


def _run_scoped_strm_scrape(
    db: Session,
    *,
    target_paths: list[str],
    overwrite: bool = True,
    download_images: bool = True,
) -> dict[str, Any]:
    """精准刮削指定文件夹/视频对应的本地 .strm 条目（绝不盲扫全库，零伪绿）。"""
    from app.models.strm_scrape import StrmScrapeItem
    from app.services.strm_scrape import scraper as strm_scraper

    clean_paths = [_norm_root(p) for p in target_paths if str(p or "").strip()]
    if not clean_paths:
        return {"ok": True, "matched": 0, "scraped": 0, "skipped": 0, "failed": 0, "message": "无待刮削文件"}

    try:
        strm_scraper.refresh_index(db)
        db.commit()
    except Exception as exc:
        logger.warning("library_repair scoped strm refresh_index failed: %s", exc)
        return {
            "ok": False,
            "matched": 0,
            "scraped": 0,
            "skipped": 0,
            "failed": len(clean_paths),
            "error": f"刷新本地 STRM 索引失败：{exc}",
            "message": f"刷新本地 STRM 索引失败：{exc}",
        }

    # 为每个目标网盘视频路径生成精确 .strm 相对路径（仅允许精确匹配或「单层账号前缀 + 完整相对路径」，禁止 2-3 级短后缀跨剧误匹配）
    target_strm_rels: list[str] = []
    target_file_names: set[str] = set()
    for p in clean_paths:
        rel_no_lead = p.lstrip("/")
        stem_rel, _ = posixpath.splitext(rel_no_lead)
        if not stem_rel:
            continue
        strm_rel = f"{stem_rel}.strm"
        target_strm_rels.append(strm_rel.lower())
        fn = posixpath.basename(strm_rel).lower()
        if fn:
            target_file_names.add(fn)

    if not target_strm_rels:
        return {"ok": True, "matched": 0, "scraped": 0, "skipped": 0, "failed": 0, "message": "无待刮削文件"}

    # SQL 按文件名精确筛选候选，避免将 StrmScrapeItem 全表载入内存
    from sqlalchemy import func

    candidate_rows: list[StrmScrapeItem] = []
    fn_list = sorted(target_file_names)
    chunk_size = 200
    for i in range(0, len(fn_list), chunk_size):
        chunk = fn_list[i : i + chunk_size]
        rows_chunk = list(
            db.scalars(
                select(StrmScrapeItem).where(func.lower(StrmScrapeItem.file_name).in_(chunk))
            ).all()
        )
        candidate_rows.extend(rows_chunk)

    rows_by_file_name: dict[str, list[StrmScrapeItem]] = {}
    for row in candidate_rows:
        fn_low = str(row.file_name or "").strip().lower()
        rows_by_file_name.setdefault(fn_low, []).append(row)

    matched_ids: list[int] = []
    ambiguous_targets: list[str] = []
    for target_rel in target_strm_rels:
        fn_low = posixpath.basename(target_rel)
        cands = rows_by_file_name.get(fn_low) or []
        exact_hits: list[int] = []
        account_prefix_hits: list[int] = []
        suffix_with_slash = "/" + target_rel
        for row in cands:
            r_low = str(row.rel_path or "").strip().lstrip("/").lower()
            if r_low == target_rel:
                exact_hits.append(int(row.id))
            elif r_low.endswith(suffix_with_slash):
                prefix_part = r_low[: -len(suffix_with_slash)]
                # 仅接受单层账号目录前缀（如 "夸克/媒体库/..."），不跨多级乱匹配
                if prefix_part and "/" not in prefix_part:
                    account_prefix_hits.append(int(row.id))

        hits = exact_hits if exact_hits else account_prefix_hits
        uniq_hits = sorted(set(hits))
        if len(uniq_hits) == 1:
            matched_ids.append(uniq_hits[0])
        elif len(uniq_hits) > 1:
            ambiguous_targets.append(f"{target_rel}（命中 {len(uniq_hits)} 条）")

    if ambiguous_targets:
        msg = (
            f"定向重刮削检测到同名多路径冲突，已拒绝自动覆写以防误伤其他剧集/账号："
            f"{'；'.join(ambiguous_targets[:5])}"
        )
        return {
            "ok": False,
            "matched": 0,
            "scraped": 0,
            "skipped": 0,
            "failed": len(ambiguous_targets),
            "ambiguous": ambiguous_targets[:20],
            "message": msg,
        }

    matched_ids = sorted(set(matched_ids))
    if not matched_ids:
        msg = "未在本地 STRM 索引中匹配到该文件夹的 .strm 文件（请确认已开启 STRM 生成并先同步目录）"
        return {
            "ok": False,
            "matched": 0,
            "scraped": 0,
            "skipped": 0,
            "failed": 0,
            "message": msg,
        }

    res = strm_scraper.scrape_items(
        db,
        item_ids=matched_ids,
        mode="overwrite" if overwrite else "missing_only",
        download_images=bool(download_images),
    )
    db.commit()
    res["matched"] = len(matched_ids)
    return res


def _refresh_emby_targets(db: Session, *, paths: list[str]) -> dict[str, Any]:
    """通知已启用的外部媒体库（Emby/Plex/飞牛）刷新指定路径。"""
    try:
        from app.services.media_post.refresh import refresh_all_enabled

        uniq_dirs = sorted({_norm_root(posixpath.dirname(p)) for p in paths if str(p or "").strip()})
        res = refresh_all_enabled(db, paths=uniq_dirs or None, trigger="library_repair")
        db.commit()
        return res
    except Exception as exc:
        logger.warning("library_repair refresh_emby failed: %s", exc)
        return {"ok": False, "error": str(exc)}


def get_repair_state() -> dict[str, Any]:
    with _REPAIR_LOCK:
        running = list(_ACTIVE_ROOTS.values())
        jobs_sorted = sorted(
            _REPAIR_JOBS.values(),
            key=lambda j: float(j.get("updated_mono") or 0.0),
            reverse=True,
        )
        active_jobs = [_serialize_repair_job(j, include_result=False) for j in jobs_sorted if not j.get("finished")]
        recent_jobs = [_serialize_repair_job(j, include_result=False) for j in jobs_sorted[:5]]
    return {
        "running": bool(running) or bool(active_jobs),
        "active_batches": running,
        "active_jobs": active_jobs,
        "recent_jobs": recent_jobs,
    }


def _is_variety_item(*, is_variety_flag: bool, category_dir: str, full_path: str) -> bool:
    """R2-64: 识别综艺文件（规则阶 is_variety 标志、分类目录或路径段命中「综艺」）。"""
    if is_variety_flag:
        return True
    cat = str(category_dir or "")
    if "综艺" in cat:
        return True
    norm_p = "/" + str(full_path or "").replace("\\", "/").strip("/") + "/"
    return "/综艺/" in norm_p


def _resolve_preview_scope(root_norm: str, scope: str | None) -> tuple[str, str]:
    """R2-75: 统一归一化 scope（兼容 /媒体库/电视剧/综艺、媒体库/电视剧/综艺、电视剧/综艺 三种写法），保留越界检测。"""
    raw = str(scope or "").strip().replace("\\", "/")
    if not raw or raw == "/":
        return root_norm, ""
    root_stripped = root_norm.strip("/")
    if raw.startswith("/"):
        cand = _norm_root(raw)
        if _is_within_root(cand, root_norm):
            rel = cand[len(root_norm) :].lstrip("/") if root_norm != "/" else cand.lstrip("/")
            return cand, rel
        return cand, raw.strip("/")
    trimmed = raw.strip("/")
    if root_stripped and (trimmed == root_stripped or trimmed.startswith(root_stripped + "/")):
        rel = trimmed[len(root_stripped) :].lstrip("/")
    else:
        rel = trimmed
    scan_root = applier.norm_join(root_norm, rel) if rel else root_norm
    return scan_root, rel


_VARIETY_REPAIR_MODES = ("auto", "date_seq", "per_file", "slot", "tmdb_season", "keep_name")
_SEASON_DIR_LEAF_RE = re.compile(r"^(?:Season\s*\d{1,2}|S\d{1,2}|Specials)$", re.IGNORECASE)


def _normalize_variety_repair_mode(raw: str | None) -> str:
    val = str(raw or "auto").strip().lower()
    return val if val in _VARIETY_REPAIR_MODES else "auto"


def _dedup_category_against_root(root_norm: str, category: str) -> str:
    """当 root_norm 已经包含分类目录尾段（例如 root=/影视/综艺 且 category=电视剧/综艺）时，去重避免 `/影视/综艺/电视剧/综艺/` 套娃。"""
    cat_clean = str(category or "").strip().strip("/")
    if not cat_clean:
        return ""
    root_segs = [s.strip().lower() for s in str(root_norm or "").strip("/").split("/") if s.strip()]
    cat_segs = [s.strip().lower() for s in cat_clean.split("/") if s.strip()]
    if not root_segs or not cat_segs:
        return cat_clean
    # 1) root 尾部完整匹配 category（如 root=/媒体库/电视剧/综艺, category=电视剧/综艺）
    if len(root_segs) >= len(cat_segs) and root_segs[-len(cat_segs) :] == cat_segs:
        return ""
    # 2) root 尾段已等于 category 尾段（如 root=/影视/综艺, category=电视剧/综艺）
    if root_segs[-1] == cat_segs[-1]:
        return ""
    # 3) root 尾段等于 category 首段（如 root=/影视/电视剧, category=电视剧/综艺 -> 仅保留 综艺）
    if len(cat_segs) > 1 and root_segs[-1] == cat_segs[0]:
        return "/".join(cat_clean.split("/")[1:])
    return cat_clean


def _resolve_custom_target_dir(
    target_dir_norm: str,
    *,
    media_type: str,
    season_folder: str,
    do_rename: bool,
) -> str:
    """自定义 target_dir 归档：开启规范重命名且为剧集/综艺时自动补全 Season XX 子目录（若 target_dir 末尾尚非季目录）。"""
    if not do_rename or media_type != "tv" or not season_folder:
        return target_dir_norm
    leaf = str(target_dir_norm or "").rstrip("/").rsplit("/", 1)[-1]
    if _SEASON_DIR_LEAF_RE.match(leaf):
        if season_folder.lower() in ("season 00", "season 0", "s00", "specials") and leaf.lower() not in (
            "season 00",
            "season 0",
            "s00",
            "specials",
        ):
            parent = target_dir_norm.rstrip("/").rsplit("/", 1)[0] or "/"
            return applier.norm_join(parent, season_folder)
        return target_dir_norm
    return applier.norm_join(target_dir_norm, season_folder)


def _plan_variety_group_renames(
    members: list[dict[str, Any]],
    *,
    title: str,
    variety_mode: str,
    extra_policy: str,
    extra_keywords: list[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """为库内重整的单个综艺作品组生成稳定、不冲突、按发布时间或槽位排序的逐文件改名计划。

    返回 `{src_fid: {"season": int, "file_name": str, "excluded": bool, "reason": str}}`。
    """
    from app.services.monitor_organize import episode_seq, renumber as variety_renumber

    eff_extra_policy = episode_seq.normalize_variety_extra_policy(extra_policy)
    eff_extra_kws = episode_seq.normalize_variety_extra_keywords(extra_keywords)
    safe_title = naming.sanitize_name(title) or "video"

    # 推导本组主季号（排除 0 / None，避免先导片被 TMDB 错配到 S00E131）
    pos_seasons = [int(m["season"]) for m in members if isinstance(m.get("season"), int) and int(m["season"]) > 0]
    main_season = max(set(pos_seasons), key=pos_seasons.count) if pos_seasons else 1

    entries: list[dict[str, Any]] = []
    out: dict[str, dict[str, Any]] = {}
    for m in members:
        f = m["file"]
        fid = str(f["fid"])
        name = str(f["name"])
        ext = os.path.splitext(name)[1] or ".mkv"
        vtags = identify.parse_variety_tags(name)
        variant_val = vtags["version_tag"] or variety_renumber._variant_of(name)
        part_val = vtags["part"] or variety_renumber._part_of(name)
        is_extra_hit, matched_kw = episode_seq.is_variety_extra_file(
            name,
            version_tag=variant_val,
            extra_keywords=eff_extra_kws,
        )
        if is_extra_hit and eff_extra_policy == episode_seq.VARIETY_EXTRA_POLICY_EXCLUDE:
            out[fid] = {
                "season": main_season,
                "file_name": name,
                "excluded": True,
                "reason": f"按加更/衍生策略排除跳过（命中：{matched_kw}）",
            }
            continue
        raw_season = m.get("season")
        if is_extra_hit and eff_extra_policy == episode_seq.VARIETY_EXTRA_POLICY_SEASON00:
            eff_season = 0
        elif isinstance(raw_season, int) and raw_season > 0:
            eff_season = raw_season
        else:
            # 先导片/未标季文件在 same_season 模式下统一归入本组主季，避免落成异常 S00E131
            eff_season = main_season

        tail = variety_renumber._build_raw_variety_tail(
            name,
            date_period=vtags["date_period"],
            period_no=vtags["period_no"],
            part=part_val,
            variant=variant_val,
        )
        entries.append(
            {
                "fid": fid,
                "old": name,
                "ext": ext,
                "season": eff_season,
                "period": variety_renumber._period_of(name),
                "period_no": vtags["period_no"],
                "date_period": vtags["date_period"],
                "part": part_val,
                "variant": variant_val,
                "tail": tail,
                "is_extra": bool(is_extra_hit),
                "extra_keyword": matched_kw,
            }
        )

    by_season: dict[int, list[dict[str, Any]]] = {}
    for e in entries:
        by_season.setdefault(int(e["season"]), []).append(e)

    for season_val, group in by_season.items():
        by_period: dict[Any, list[dict[str, Any]]] = {}
        for item in group:
            pkey = item["period_no"] if item["period_no"] is not None else item["date_period"]
            by_period.setdefault(pkey, []).append(item)
        ordered = sorted(
            group,
            key=lambda x: variety_renumber._date_seq_sort_key(
                x,
                by_period.get(x["period_no"] if x["period_no"] is not None else x["date_period"], [x]),
            ),
        )
        if variety_mode == "slot":
            used_slots: set[int] = set()
            for idx, item in enumerate(ordered, start=1):
                slot = episode_seq.compute_variety_slot_episode(
                    period_no=item["period_no"],
                    date_period=item["date_period"],
                    part=item["part"],
                    version_tag=item["variant"],
                )
                if slot is None:
                    slot = idx
                while slot in used_slots:
                    slot += 1
                used_slots.add(slot)
                fname = naming.truncate_filename_utf8(f"{safe_title}.S{season_val:02d}E{slot:04d}{item['tail']}{item['ext']}")
                note = "综艺槽位重命名" + (f"（归入 Season 00：{item['extra_keyword']}）" if season_val == 0 and item["is_extra"] else "")
                out[item["fid"]] = {"season": season_val, "file_name": fname, "excluded": False, "reason": note}
        else:
            # date_seq / per_file：按发布时间与期号顺序独立编集 E01..E0N，不折叠上下/加更
            pad_w = 3 if len(ordered) >= 100 else 2
            for idx, item in enumerate(ordered, start=1):
                fname = naming.truncate_filename_utf8(
                    f"{safe_title}.S{season_val:02d}E{idx:0{pad_w}d}{item['tail']}{item['ext']}"
                )
                note = "按发布时间顺序独立编集" + (f"（归入 Season 00：{item['extra_keyword']}）" if season_val == 0 and item["is_extra"] else "")
                out[item["fid"]] = {"season": season_val, "file_name": fname, "excluded": False, "reason": note}
    return out


def preview_library_repair(
    db: Session,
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
    job_id: str | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """F-062 + v2.38.4 预览：支持指定文件夹自由组合「重新命名 / 移动位置（标准或指定目录）/ 重新刮削」三个独立可选开关。"""
    if not do_rename and not do_move and not do_scrape:
        from app.core.errors import bad_request

        raise bad_request("LIBRARY_REPAIR_NO_ACTION", "请至少勾选「重新命名」「移动位置」或「重新刮削」中的一项")

    root_norm = _norm_root(root)
    target_dir_norm = _normalize_optional_target_dir(target_dir) if do_move else None
    scan_root, scope_clean = _resolve_preview_scope(root_norm, scope)
    if not _is_within_root(scan_root, root_norm):
        from app.core.errors import bad_request

        raise bad_request("LIBRARY_REPAIR_OUTSIDE_ROOT", f"范围 {scan_root} 越界，必须位于 {root_norm} 内")

    capped_max = max(1, min(int(max_items or 200), 1000))
    # R2-102: preview 与 apply 共享 _ACTIVE_ROOTS 互斥锁，并发第二次请求返回 409 LIBRARY_REPAIR_BUSY
    with _REPAIR_LOCK:
        active_info = _ACTIVE_ROOTS.get(root_norm)
        if active_info is not None:
            from app.core.errors import conflict

            raise conflict(
                "LIBRARY_REPAIR_BUSY",
                f"目录 {root_norm} 已有库内重整任务正在执行（{active_info.get('action') or 'running'}），请稍后重试",
                detail=json.dumps(active_info, ensure_ascii=False),
            )
        _ACTIVE_ROOTS[root_norm] = {
            "root": root_norm,
            "scope": scope_clean,
            "action": "preview",
            "job_id": job_id,
            "started_at": datetime.now(timezone.utc).isoformat(),
        }

    try:
        return _preview_library_repair_impl(
            db,
            root_norm=root_norm,
            scan_root=scan_root,
            scope_clean=scope_clean,
            media_type=media_type,
            account_id=account_id,
            account_name=account_name,
            capped_max=capped_max,
            use_tmdb=use_tmdb,
            ai_enabled=ai_enabled,
            include_variety=include_variety,
            variety_mode=variety_mode,
            variety_extra_policy=variety_extra_policy,
            ignore_path_prior=ignore_path_prior,
            do_rename=bool(do_rename),
            do_move=bool(do_move),
            target_dir_norm=target_dir_norm,
            do_scrape=bool(do_scrape),
            scrape_overwrite=bool(scrape_overwrite),
            adapter_override=adapter_override,
            job_id=job_id,
            cancel_event=cancel_event,
        )
    finally:
        with _REPAIR_LOCK:
            _ACTIVE_ROOTS.pop(root_norm, None)


def _preview_library_repair_impl(
    db: Session,
    *,
    root_norm: str,
    scan_root: str,
    scope_clean: str,
    media_type: str,
    account_id: int | None,
    account_name: str | None,
    capped_max: int,
    use_tmdb: bool,
    ai_enabled: bool,
    include_variety: bool,
    variety_mode: str | None = None,
    variety_extra_policy: str | None = None,
    ignore_path_prior: bool = False,
    do_rename: bool = True,
    do_move: bool = True,
    target_dir_norm: str | None = None,
    do_scrape: bool = False,
    scrape_overwrite: bool = True,
    adapter_override: Any,
    job_id: str | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    if adapter_override is not None:
        account_id_val = int(account_id or 0)
        account_name_val = str(account_name or "override")
        adapter = adapter_override
    else:
        account, adapter = _pick_account_and_adapter(db, account_id=account_id, account_name=account_name)
        account_id_val = int(account.id)
        account_name_val = str(account.name)

    from app.services import task_heartbeat

    with task_heartbeat.start_task(
        f"library_repair:preview:{scan_root}",
        kind="library_repair",
        module="library_repair",
        action="preview",
        name=f"库内重整预览（{scan_root}）",
        stage="scan",
        progress="正在扫描目录...",
        timeout_seconds=600.0,
    ) as hb:
        def _on_scan_progress(dirs_cnt: int, files_cnt: int, cur_dir: str) -> None:
            msg = f"正在扫描目录（已扫 {dirs_cnt} 个目录，发现 {files_cnt} 个视频文件）"
            hb.beat("scan", progress=msg, done=files_cnt, total=0)
            _update_repair_job(job_id, stage="scan", done=files_cnt, total=0, current_file=cur_dir, message=msg)

        import inspect as _inspect

        scan_sig = _inspect.signature(_scan_remote_video_files)
        if "progress_cb" in scan_sig.parameters:
            files = _scan_remote_video_files(
                adapter,
                scan_root,
                max_items=capped_max,
                progress_cb=_on_scan_progress,
                cancel_event=cancel_event,
            )
        else:
            files = _scan_remote_video_files(adapter, scan_root, max_items=capped_max)
        classify.upgrade_legacy_defaults(db)
        # R2-65: 立即提交初始规则检查，避免在逐文件 TMDB/AI 网络识别期间长期持有 SQLite 写锁
        try:
            db.commit()
        except Exception:
            db.rollback()
        rules_by_type = classify.load_rules(db)
        templates = naming.resolve_templates(db)

        # 纯「仅重新刮削」或「仅移动到指定目录（不改名）」快速路径：无需强制逐文件 TMDB/AI 识别
        fast_scrape_only = (not do_rename) and (not do_move) and do_scrape
        fast_direct_move_only = do_move and (not do_rename) and bool(target_dir_norm)
        if fast_scrape_only or fast_direct_move_only:
            summary = {
                "same": 0,
                "rename_only": 0,
                "move": 0,
                "merge": 0,
                "scrape_only": 0,
                "conflict": 0,
                "needs_confirm": 0,
            }
            flat_items: list[dict[str, Any]] = []
            existing_paths: dict[str, tuple[str, int]] = {f["full_path"]: (f["fid"], int(f["size"] or 0)) for f in files}
            for f in files:
                src_path = f["full_path"]
                src_dir = posixpath.dirname(src_path)
                if fast_scrape_only:
                    dst_path = src_path
                    action = "scrape_only"
                    reason = "仅重新刮削（保留原文件名与目录位置，覆盖更新 NFO/海报）" if scrape_overwrite else "仅补齐缺失刮削（保留原文件名与目录位置）"
                else:
                    dst_path = applier.norm_join(str(target_dir_norm), f["name"])
                    if dst_path == src_path:
                        action = "scrape_only" if do_scrape else "same"
                        reason = "已在目标目录内，仅执行重新刮削" if do_scrape else "已在目标目录内，无需移动"
                    elif dst_path in existing_paths and existing_paths[dst_path][0] != f["fid"]:
                        action = "conflict"
                        reason = "目标目录已存在同名文件"
                    else:
                        action = "move"
                        reason = f"仅移动至指定目录 {target_dir_norm}（保留原文件名）" + (" + 重新刮削" if do_scrape else "")
                summary[action] += 1
                flat_items.append(
                    {
                        "src_fid": f["fid"],
                        "src_path": src_path,
                        "dst_path": dst_path,
                        "old_name": f["name"],
                        "new_name": posixpath.basename(dst_path),
                        "action": action,
                        "media_type": media_type or "auto",
                        "title": os.path.splitext(f["name"])[0],
                        "year": None,
                        "tmdb_id": None,
                        "stage": "direct",
                        "confidence": 1.0,
                        "reason": reason,
                        "size": f["size"],
                        "selected": action in ("move", "scrape_only"),
                    }
                )

            # 同批目标名重名冲突保护
            dst_occ: dict[str, list[dict[str, Any]]] = {}
            for entry in flat_items:
                if entry["action"] == "move":
                    nd = _norm_root(entry["dst_path"])
                    dst_occ.setdefault(nd, []).append(entry)
            for nd, occ in dst_occ.items():
                if len(occ) >= 2:
                    for entry in occ:
                        summary["move"] -= 1
                        summary["conflict"] += 1
                        entry["action"] = "conflict"
                        entry["selected"] = False
                        entry["reason"] = f"目标名冲突：{len(occ)} 个源文件指向同一目标"

            returned_items = flat_items[: max(200, capped_max)]
            plan_log = operation_logs.write_operation_log(
                db,
                module="library_repair",
                action="preview",
                status="success",
                trigger="manual",
                target_type="library",
                target_id=str(account_id_val),
                target_name=scan_root,
                summary=f"指定文件夹重整预览：{scan_root} 共 {len(flat_items)} 文件（移动 {summary['move']} / 仅刮削 {summary['scrape_only']} / 冲突 {summary['conflict']}）",
                detail={
                    "root": root_norm,
                    "scope": scope_clean,
                    "scan_root": scan_root,
                    "account_id": account_id_val,
                    "account_name": account_name_val,
                    "include_variety": bool(include_variety),
                    "skipped_variety": 0,
                    "do_rename": bool(do_rename),
                    "do_move": bool(do_move),
                    "target_dir": target_dir_norm,
                    "do_scrape": bool(do_scrape),
                    "scrape_overwrite": bool(scrape_overwrite),
                    "summary": summary,
                    "item_total": len(flat_items),
                    "items": returned_items,
                },
            )
            db.flush()
            plan_id_val = int(plan_log) if isinstance(plan_log, int) else (int(plan_log.id) if getattr(plan_log, "id", None) is not None else 0)
            return {
                "ok": True,
                "plan_id": plan_id_val,
                "root": root_norm,
                "scope": scope_clean,
                "account_id": account_id_val,
                "account_name": account_name_val,
                "include_variety": bool(include_variety),
                "skipped_variety": 0,
                "do_rename": bool(do_rename),
                "do_move": bool(do_move),
                "target_dir": target_dir_norm,
                "do_scrape": bool(do_scrape),
                "scrape_overwrite": bool(scrape_overwrite),
                "total_scanned": len(files),
                "item_total": len(flat_items),
                "batches": [],
                "items": returned_items,
                "summary": summary,
            }

        # 1. 逐文件识别
        analyzed: list[dict[str, Any]] = []
        total_files = len(files)
        _update_repair_job(
            job_id,
            stage="identify",
            done=0,
            total=total_files,
            message=f"扫描完成，共 {total_files} 个视频文件，开始识别...",
        )
        for idx_f, f in enumerate(files, start=1):
            if cancel_event is not None and cancel_event.is_set():
                raise _LibraryRepairCancelled("预览识别已取消")
            msg_id = f"正在识别 {idx_f}/{total_files}：{f['name']}"
            hb.beat("identify", progress=msg_id, done=idx_f, total=total_files)
            _update_repair_job(
                job_id,
                stage="identify",
                done=idx_f,
                total=total_files,
                current_file=str(f["name"]),
                message=msg_id,
            )
            full_rel_from_root = f["full_path"][len(root_norm) :].lstrip("/") if f["full_path"].startswith(root_norm) else f["rel_path"]
            parent_rel_from_root = posixpath.dirname(full_rel_from_root) if "/" in full_rel_from_root else ""
            parent_work = identify.work_title_from_parent(parent_rel_from_root)
            res = identify.identify_file(
                db,
                file_name=f["name"],
                parent_dir=parent_rel_from_root,
                directory_title=parent_work,
                path_hint=f["full_path"],
                media_type_hint=media_type if media_type in ("movie", "tv") else "auto",
                use_tmdb=use_tmdb,
                ai_enabled=ai_enabled,
            )
            # R2-65 / T2: 每条识别若写入了 TMDB 缓存通过 write_gate 立即提交释放写锁，不跨网络请求持锁
            if db.new or db.dirty or db.deleted:
                from app.services.write_gate import run_in_write_gate

                try:
                    run_in_write_gate(
                        db,
                        db.commit,
                        task=f"library_repair:preview:{scan_root}",
                        module="library_repair",
                        action="preview_cache_commit",
                        budget_s=5.0,
                        register_heartbeat=False,
                    )
                except Exception as exc:
                    logger.debug("library_repair preview cache commit failed: %s", exc)
                    db.rollback()
            mt = res.media_type or identify.media_type_from_path(f["full_path"]) or ("tv" if res.season is not None or res.episode is not None else "movie")
            rules = rules_by_type.get(mt, [])
            rule = None
            if not ignore_path_prior:
                segments = classify.path_segments(root_norm, parent_rel_from_root)
                rule = classify.match_rule_by_path(rules, segments)
            if rule is None:
                rule, _ = classify.match_rule(rules, res.details)
            category_dir = (rule.target or "").strip("/") if rule else ("电视剧/未分类" if mt == "tv" else "电影/未分类")
            is_variety = _is_variety_item(is_variety_flag=bool(res.is_variety), category_dir=category_dir, full_path=f["full_path"])
            analyzed.append(
                {
                    "file": f,
                    "parent_rel_from_root": parent_rel_from_root,
                    "parent_work": parent_work,
                    "media_type": mt,
                    "title": str(res.title or "").strip(),
                    "year": res.year,
                    "season": res.season if res.season is not None else (1 if mt == "tv" and res.episode is not None else None),
                    "episode": res.episode,
                    "tmdb_id": res.tmdb_id,
                    "stage": res.stage,
                    "confidence": float(res.confidence or 0.0),
                    "needs_confirm": bool(res.needs_confirm),
                    "category_dir": category_dir,
                    "reason": res.reason or "",
                    "is_variety": is_variety,
                    "suffix_tags": identify.suffix_tags(res),
                }
            )

    # 2. 组级归一（R2-27 / R2-28 两遍聚类：先聚正常作品组，再把残渣目录如 `5 1` 归并到同级唯一非残渣剧集组，消除扫描顺序依赖）
    group_buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
    residue_rows: list[dict[str, Any]] = []
    for row in analyzed:
        if identify._is_residue_title(row["title"]):
            residue_rows.append(row)
            continue
        mt = row["media_type"]
        norm_t = identify._normalize_for_compare(row["title"])
        row_tmdb = str(row.get("tmdb_id") or "").strip()
        # 归并同 tmdb_id 或含括号双语标题（如 `夜曲 (Nocturne)` 与 `Nocturne`）
        placed = False
        for (gmt, gkey), members in group_buckets.items():
            if gmt != mt:
                continue
            same_tmdb = bool(row_tmdb and any(str(m.get("tmdb_id") or "").strip() == row_tmdb for m in members))
            if same_tmdb or (norm_t and gkey and (norm_t == gkey or (len(min(norm_t, gkey, key=len)) >= 4 and (norm_t in gkey or gkey in norm_t)))):
                members.append(row)
                placed = True
                break
        if not placed:
            key = norm_t or f"raw:{row['file']['fid']}"
            group_buckets.setdefault((mt, key), []).append(row)

    for row in residue_rows:
        mt = row["media_type"]
        placed = False
        if row["episode"] is not None:
            same_mt_groups = [
                m
                for (gmt, _), m in group_buckets.items()
                if gmt == mt and m and not identify._is_residue_title(m[0]["title"])
            ]
            same_cat_groups = [m for m in same_mt_groups if any(x.get("category_dir") == row.get("category_dir") for x in m)]
            candidates = same_cat_groups if same_cat_groups else same_mt_groups
            if len(candidates) == 1:
                target_group = candidates[0]
                row_se = (row.get("season"), row.get("episode"))
                existing_se = {(x.get("season"), x.get("episode")) for x in target_group if x.get("episode") is not None}
                if row_se not in existing_se:
                    target_group.append(row)
                    row["reason"] = (row["reason"] + "；" if row["reason"] else "") + "已按同级唯一剧集组归并"
                    placed = True
        if not placed:
            norm_t = identify._normalize_for_compare(row["title"])
            key = norm_t or f"raw:{row['file']['fid']}"
            group_buckets.setdefault((mt, key), []).append(row)

    summary = {"same": 0, "rename_only": 0, "move": 0, "merge": 0, "scrape_only": 0, "conflict": 0, "needs_confirm": 0}
    skipped_variety = 0
    batches: list[dict[str, Any]] = []
    flat_items: list[dict[str, Any]] = []
    item_batch_map: dict[int, dict[str, int]] = {}
    existing_paths: dict[str, tuple[str, int]] = {f["full_path"]: (f["fid"], int(f["size"] or 0)) for f in files}

    # 读取全局综艺集号与加更策略（支持本次预览显式覆写）
    from app.services import system_settings as sys_settings

    raw_vmode = _normalize_variety_repair_mode(variety_mode)
    if raw_vmode == "auto":
        global_vmode = sys_settings.get_variety_episode_mode(db)
        eff_variety_mode = "slot" if global_vmode == "slot" else "date_seq"
    else:
        eff_variety_mode = raw_vmode

    default_extra_policy, eff_variety_extra_kws = sys_settings.get_variety_extra_config(db)
    if variety_extra_policy is not None and str(variety_extra_policy).strip():
        eff_variety_extra_policy = str(variety_extra_policy).strip().lower()
    else:
        eff_variety_extra_policy = default_extra_policy

    for (mt, gkey), members in group_buckets.items():
        def _rank(r: dict[str, Any]) -> tuple:
            valid = 1 if (r["title"] and not identify._is_residue_title(r["title"])) else 0
            has_tmdb = 1 if r["tmdb_id"] else 0
            st_rank = 3 if r["stage"] == "tmdb" else (2 if r["stage"] == "ai" else 1)
            cjk = 1 if any("\u4e00" <= c <= "\u9fff" for c in r["title"]) else 0
            return (valid, has_tmdb, st_rank, round(r["confidence"], 3), cjk, 1 if r["year"] else 0, len(r["title"]))

        anchor = max(members, key=_rank)
        a_title = anchor["title"]
        a_year = anchor["year"]
        a_tmdb_id = anchor["tmdb_id"]
        a_cat = anchor["category_dir"]
        deduped_cat = _dedup_category_against_root(root_norm, a_cat)
        source_dirs: set[str] = set()
        batch_files: list[dict[str, Any]] = []
        batch_stats = {"same": 0, "rename_only": 0, "move": 0, "merge": 0, "scrape_only": 0, "conflict": 0, "needs_confirm": 0}
        target_dir_sample = ""

        # 判断是否多源目录合并
        distinct_work_dirs = {posixpath.dirname(m["file"]["full_path"]) for m in members}
        is_multi_dir = len(distinct_work_dirs) > 1

        # 综艺/TMDB 全季精准归档：预计算全组无冲突改名与季度归档表
        variety_rename_map: dict[str, dict[str, Any]] = {}
        group_has_variety = any(bool(m.get("is_variety")) for m in members)
        if (
            eff_variety_mode == "tmdb_season"
            and mt == "tv"
            and do_rename
            and a_tmdb_id
            and (include_variety or not group_has_variety)
        ):
            from app.services.monitor_organize import tmdb_season_matcher

            tmdb_members = [
                {
                    "file": m["file"],
                    "season": m.get("season"),
                    "parent_dir": posixpath.dirname(m["file"]["full_path"]),
                }
                for m in members
            ]
            variety_rename_map = tmdb_season_matcher.plan_tmdb_season_group(
                db,
                tmdb_members,
                tmdb_id=int(a_tmdb_id),
                show_title=a_title,
                extra_policy=eff_variety_extra_policy,
            )
        elif (
            group_has_variety
            and include_variety
            and do_rename
            and eff_variety_mode != "keep_name"
            and a_title
            and not identify._is_residue_title(a_title)
        ):
            variety_rename_map = _plan_variety_group_renames(
                members,
                title=a_title,
                variety_mode=eff_variety_mode,
                extra_policy=eff_variety_extra_policy,
                extra_keywords=eff_variety_extra_kws,
            )

        for m in members:
            f = m["file"]
            src_path = f["full_path"]
            src_dir = posixpath.dirname(src_path)
            source_dirs.add(src_dir)
            ext = os.path.splitext(f["name"])[1] or ".mkv"
            effective_title = a_title or m["title"]
            effective_year = a_year or m["year"]
            item_reason = m["reason"]
            is_variety_row = bool(m.get("is_variety"))
            vplan = variety_rename_map.get(str(f["fid"]))

            # R2-64: 默认排除综艺分类，仅在显式 include_variety=True 时纳入重整计划
            if is_variety_row and not include_variety:
                skipped_variety += 1
                action = "same"
                dst_path = src_path
                item_reason = (item_reason + "；" if item_reason else "") + "综艺分类默认跳过（如需整理请显式开启 include_variety=true）"
            elif vplan and vplan.get("excluded"):
                action = "same"
                dst_path = src_path
                item_reason = (item_reason + "；" if item_reason else "") + str(vplan.get("reason") or "按加更/衍生策略排除跳过")
            elif vplan and vplan.get("needs_confirm"):
                action = "needs_confirm"
                dst_path = src_path
                item_reason = str(vplan.get("reason") or "TMDB 全季匹配置信度不足，需人工确认")
            else:
                eff_season_for_plan = vplan["season"] if vplan is not None else m["season"]
                eff_ep_for_plan = vplan["episode"] if (vplan is not None and vplan.get("episode") is not None) else m["episode"]
                plan = None
                if effective_title and not identify._is_residue_title(effective_title):
                    plan = naming.build_name_plan(
                        media_type=mt,
                        title=effective_title,
                        year=effective_year,
                        season=eff_season_for_plan,
                        episode=eff_ep_for_plan,
                        ext=ext,
                        category=deduped_cat,
                        tmdb_id=a_tmdb_id,
                        templates=templates,
                        suffix_tags=m.get("suffix_tags") or (),
                        origin_name=posixpath.basename(src_path),
                    )

                if plan is None or (m["needs_confirm"] and anchor["needs_confirm"] and not (vplan and vplan.get("status") == "matched")) or (m["stage"] == "rule" and anchor["stage"] == "rule" and anchor["confidence"] < 0.75 and not (vplan and vplan.get("status") == "matched")) or identify._is_residue_title(effective_title):
                    action = "needs_confirm"
                    dst_path = src_path
                else:
                    if not do_move:
                        # 仅原地改名（不移动目录位置）
                        dst_dir = src_dir
                    elif target_dir_norm:
                        # 移动到用户指定的自定义目标目录（开启规范重命名且为剧集/综艺时自动补全 Season XX）
                        candidate_dst = _resolve_custom_target_dir(
                            target_dir_norm,
                            media_type=mt,
                            season_folder=plan.season_folder,
                            do_rename=do_rename,
                        )
                        if _is_within_root(candidate_dst, target_dir_norm) or _is_within_root(candidate_dst, root_norm):
                            dst_dir = candidate_dst
                        else:
                            dst_dir = target_dir_norm
                    else:
                        rel_dir = "/".join(
                            naming.derive_dir_parts(
                                layout="auto",
                                category=deduped_cat,
                                folder_name=plan.folder_name,
                                season_folder=plan.season_folder,
                                source_parent_rel=m["parent_rel_from_root"],
                            )
                        )
                        dst_dir = applier.norm_join(root_norm, rel_dir)
                    target_dir_sample = dst_dir
                    if not do_rename:
                        planned_file_name = f["name"]
                    elif vplan is not None:
                        planned_file_name = str(vplan["file_name"])
                        if vplan.get("reason"):
                            item_reason = str(vplan["reason"]) if eff_variety_mode == "tmdb_season" else ((item_reason + "；" if item_reason else "") + str(vplan["reason"]))
                    elif is_variety_row and eff_variety_mode == "keep_name":
                        planned_file_name = f["name"]
                    else:
                        planned_file_name = plan.file_name
                    dst_path = applier.norm_join(dst_dir, planned_file_name)
                    dst_in_allowed = _is_within_root(dst_path, root_norm) or (
                        bool(target_dir_norm) and _is_within_root(dst_path, str(target_dir_norm))
                    )
                    if not dst_in_allowed:
                        action = "needs_confirm"
                    elif dst_path == src_path:
                        if do_scrape:
                            action = "scrape_only"
                            item_reason = (item_reason + "；" if item_reason else "") + "路径已规范，将仅执行重新刮削"
                        else:
                            action = "same"
                    elif dst_path in existing_paths and existing_paths[dst_path][0] != f["fid"]:
                        action = "conflict"
                    elif dst_dir == src_dir:
                        action = "rename_only"
                    elif is_multi_dir and not target_dir_norm:
                        action = "merge"
                    else:
                        action = "move"

            summary[action] += 1
            batch_stats[action] += 1
            item_entry = {
                "src_fid": f["fid"],
                "src_path": src_path,
                "dst_path": dst_path,
                "old_name": f["name"],
                "new_name": posixpath.basename(dst_path),
                "action": action,
                "media_type": mt,
                "title": effective_title,
                "year": effective_year,
                "tmdb_id": a_tmdb_id,
                "stage": m["stage"],
                "confidence": round(float(vplan["confidence"]) if (vplan and "confidence" in vplan) else m["confidence"], 3),
                "reason": item_reason,
                "size": f["size"],
                "selected": action in ("rename_only", "move", "merge", "scrape_only"),
            }
            batch_files.append(item_entry)
            flat_items.append(item_entry)
            item_batch_map[id(item_entry)] = batch_stats

        batches.append(
            {
                "group_key": f"{mt}:{gkey}",
                "media_type": mt,
                "title": a_title or "(未识别)",
                "year": a_year,
                "tmdb_id": a_tmdb_id,
                "sources": sorted(source_dirs),
                "target_dir": target_dir_sample,
                "is_merge": is_multi_dir and len(source_dirs) > 1,
                "files": batch_files,
                "stats": batch_stats,
            }
        )

    # R2-64 预览端重名冲突防护：同一 dst_path 被 >=2 个源文件占用时，全部可执行项降级为 conflict 并取消勾选
    dst_occupants: dict[str, list[dict[str, Any]]] = {}
    for entry in flat_items:
        if entry["action"] in ("same", "rename_only", "move", "merge"):
            norm_dst = _norm_root(entry.get("dst_path") or "")
            if norm_dst:
                dst_occupants.setdefault(norm_dst, []).append(entry)
    for norm_dst, occupants in dst_occupants.items():
        if len(occupants) < 2:
            continue
        conflict_note = f"目标名冲突：{len(occupants)} 个源文件指向同一目标"
        for entry in occupants:
            old_act = entry["action"]
            if old_act in ("rename_only", "move", "merge"):
                summary[old_act] -= 1
                summary["conflict"] += 1
                bstats = item_batch_map.get(id(entry))
                if bstats is not None:
                    bstats[old_act] -= 1
                    bstats["conflict"] += 1
                entry["action"] = "conflict"
                entry["selected"] = False
                entry["reason"] = (entry["reason"] + "；" if entry["reason"] else "") + conflict_note

    returned_items = flat_items[: max(200, capped_max)]
    # v2.41.4: 预览落库仅持久化「需要处理/待确认/冲突」的非 same 项，避免 190+ 条无变更 same 项撑爆 detail_json
    persisted_items = [it for it in returned_items if str(it.get("action") or "") != "same"]
    plan_log = operation_logs.write_operation_log(
        db,
        module="library_repair",
        action="preview",
        status="success",
        trigger="manual",
        target_type="library",
        target_id=str(account_id_val),
        target_name=scan_root,
        summary=f"库内重整预览：{scan_root} 共 {len(flat_items)} 文件（移动 {summary['move'] + summary['merge']} / 改名 {summary['rename_only']} / 仅刮削 {summary['scrape_only']} / 冲突 {summary['conflict']} / 待确认 {summary['needs_confirm']}）",
        detail={
            "root": root_norm,
            "scope": scope_clean,
            "scan_root": scan_root,
            "account_id": account_id_val,
            "account_name": account_name_val,
            "include_variety": bool(include_variety),
            "skipped_variety": skipped_variety,
            "do_rename": bool(do_rename),
            "do_move": bool(do_move),
            "target_dir": target_dir_norm,
            "do_scrape": bool(do_scrape),
            "scrape_overwrite": bool(scrape_overwrite),
            "summary": summary,
            "item_total": len(flat_items),
            "items": persisted_items,
        },
    )
    db.flush()
    plan_id_val = int(plan_log) if isinstance(plan_log, int) else (int(plan_log.id) if getattr(plan_log, "id", None) is not None else 0)
    return {
        "ok": True,
        "plan_id": plan_id_val,
        "root": root_norm,
        "scope": scope_clean,
        "account_id": account_id_val,
        "account_name": account_name_val,
        "include_variety": bool(include_variety),
        "skipped_variety": skipped_variety,
        "do_rename": bool(do_rename),
        "do_move": bool(do_move),
        "target_dir": target_dir_norm,
        "do_scrape": bool(do_scrape),
        "scrape_overwrite": bool(scrape_overwrite),
        "total_scanned": len(files),
        "item_total": len(flat_items),
        "batches": batches,
        "items": returned_items,
        "summary": summary,
    }


def _validate_apply_items_within_root(
    actionable: list[dict[str, Any]],
    root_norm: str,
    target_dir_norm: str | None = None,
) -> None:
    """D-48: 执行/提交前整体校验所有待操作项的 src_path 位于 root 内、dst_path 位于 root 或自定义 target_dir 内。"""
    from app.core.errors import bad_request

    for it in actionable:
        raw_src = str(it.get("src_path") or "").strip()
        raw_dst = str(it.get("dst_path") or "").strip()
        if raw_src:
            src_norm = _norm_root(raw_src)
            if not _is_within_root(src_norm, root_norm):
                raise bad_request(
                    "LIBRARY_REPAIR_PATH_OUT_OF_ROOT",
                    f"路径越界已拒绝：源路径 {src_norm} 不在根目录 {root_norm} 内",
                )
        if raw_dst:
            dst_norm = _norm_root(raw_dst)
            dst_ok = _is_within_root(dst_norm, root_norm) or (
                bool(target_dir_norm) and _is_within_root(dst_norm, str(target_dir_norm))
            )
            if not dst_ok:
                raise bad_request(
                    "LIBRARY_REPAIR_PATH_OUT_OF_ROOT",
                    f"路径越界已拒绝：目标路径 {dst_norm} 不在根目录 {root_norm} 或目标目录 {target_dir_norm or '-'} 内",
                )


def apply_library_repair(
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
    adapter_override: Any = None,
    job_id: str | None = None,
    cancel_event: threading.Event | None = None,
    max_consecutive_failures: int = _CONSECUTIVE_FAILURE_CIRCUIT_LIMIT,
) -> dict[str, Any]:
    """F-062 + v2.38.4 执行库内重整：支持独立或组合执行改名/移动/精准重刮削 + 重建 STRM + 外部媒体库刷新。"""
    from app.core.errors import bad_request

    started = time.monotonic()
    root_norm = _norm_root(root)
    plan_items: list[dict[str, Any]] = []
    plan_target_dir: str | None = None
    plan_do_scrape = False
    plan_scrape_overwrite = True
    if plan_id:
        plan_row = db.get(OperationLog, int(plan_id))
        if plan_row is None or plan_row.module != "library_repair":
            raise bad_request("LIBRARY_REPAIR_PLAN_NOT_FOUND", "指定的预览计划不存在")
        pdetail = operation_logs.safe_load_detail_json(plan_row.detail_json)
        if pdetail.get("_corrupted") and items is None:
            raise bad_request(
                "LIBRARY_REPAIR_PLAN_CORRUPTED",
                "历史预览计划明细因早期超长截断已损坏，请重新执行一次「预览重整」后再应用",
            )
        root_norm = _norm_root(pdetail.get("root") or root_norm)
        plan_target_dir = pdetail.get("target_dir")
        plan_do_scrape = bool(pdetail.get("do_scrape", False))
        plan_scrape_overwrite = bool(pdetail.get("scrape_overwrite", True))
        account_id = account_id or pdetail.get("account_id")
        account_name = account_name or pdetail.get("account_name")
        plan_items = list(pdetail.get("items") or [])
    if items is not None:
        plan_items = list(items)

    target_dir_norm = _normalize_optional_target_dir(target_dir if target_dir is not None else plan_target_dir)
    eff_do_scrape = plan_do_scrape if do_scrape is None else bool(do_scrape)
    eff_scrape_overwrite = plan_scrape_overwrite if scrape_overwrite is None else bool(scrape_overwrite)

    actionable = [it for it in plan_items if str(it.get("action") or "") in ("rename_only", "move", "merge", "scrape_only")]
    if len(actionable) > 200 and not force:
        raise bad_request("LIBRARY_REPAIR_LIMIT_EXCEEDED", f"单次重整超过 200 个文件（当前 {len(actionable)}），请分批或显式传 force=true")
    _validate_apply_items_within_root(actionable, root_norm, target_dir_norm)

    with _REPAIR_LOCK:
        active_info = _ACTIVE_ROOTS.get(root_norm)
        if active_info is not None:
            from app.core.errors import conflict

            raise conflict(
                "LIBRARY_REPAIR_BUSY",
                f"目录 {root_norm} 已有重整任务正在执行（{active_info.get('action') or 'running'}）",
                detail=json.dumps(active_info, ensure_ascii=False),
            )
        _ACTIVE_ROOTS[root_norm] = {
            "root": root_norm,
            "action": "apply",
            "job_id": job_id,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "total": len(actionable),
        }

    moved = 0
    renamed = 0
    planned = 0
    unchanged = 0
    skipped = 0
    failed = 0
    conflicts = 0
    consecutive_failures = 0
    cancelled_early = False
    circuit_broken = False
    executed_records: list[dict[str, Any]] = []
    moved_src_dirs: list[str] = []
    errors: list[str] = []
    dir_cache: dict[str, str] = {}
    # 同批次目标目录已有文件名缓存：避免同季 40 集重复调 40 次 list_dir_names
    dir_existing_names_cache: dict[str, set[str]] = {}
    circuit_limit = max(1, int(max_consecutive_failures or _CONSECUTIVE_FAILURE_CIRCUIT_LIMIT))

    from app.services import task_heartbeat
    from app.services.account_write_coordinator import acquire_account_write, normalize_account_key

    resolved_acc_name_pre = str(account_name or "").strip()
    if not resolved_acc_name_pre and account_id:
        acc_row_pre = db.get(DriveAccount, int(account_id))
        if acc_row_pre is not None:
            resolved_acc_name_pre = str(acc_row_pre.name or "").strip()
    if not resolved_acc_name_pre and adapter_override is None:
        try:
            from app.services.drive_accounts import account_sort_key

            enabled_accs = sorted(
                db.execute(select(DriveAccount).where(DriveAccount.enabled.is_(True))).scalars().all(),
                key=account_sort_key,
            )
            if enabled_accs:
                resolved_acc_name_pre = str(enabled_accs[0].name or "").strip()
        except Exception as acc_exc:
            logger.debug("library_repair resolve default account_name skipped: %s", acc_exc)
    write_key_pre = normalize_account_key(resolved_acc_name_pre or None, is_local=False)
    write_paths_pre = [root_norm] + ([_norm_root(target_dir or plan_target_dir)] if (target_dir or plan_target_dir) else [])

    try:
      with acquire_account_write(
          write_key_pre,
          paths=write_paths_pre,
          owner=f"library_repair:{root_norm}",
          wait_seconds=180.0,
      ), task_heartbeat.start_task(
          f"library_repair:apply:{root_norm}",
          kind="library_repair",
          module="library_repair",
          action="apply",
          name=f"库内重整执行（{root_norm}）",
          stage="apply",
          progress=f"准备执行（共 {len(actionable)} 项）",
          timeout_seconds=600.0,
      ) as hb_apply:
        if adapter_override is not None:
            adapter = adapter_override
            acc_id = int(account_id or 0)
            acc_name = str(account_name or "override")
            drive_type = str(getattr(adapter, "DRIVE_TYPE", "") or "").strip().lower()
        else:
            account, adapter = _pick_account_and_adapter(db, account_id=account_id, account_name=account_name)
            acc_id = int(account.id)
            acc_name = str(account.name)
            drive_type = str(getattr(account, "drive_type", "") or "").strip().lower()

        pacing_min, pacing_max = _DRIVE_WRITE_PACING.get(drive_type, _DEFAULT_WRITE_PACING)
        enable_pacing = (adapter_override is None) and (not dry_run)

        # 按 rename_only → move → merge → scrape_only 顺序串行执行
        order = {"rename_only": 1, "move": 2, "merge": 3, "scrape_only": 4}
        ordered = sorted(plan_items, key=lambda x: order.get(str(x.get("action") or ""), 9))
        scrape_target_paths: list[str] = []

        # R2-64 执行端重名冲突二次校验：同一 dst_path 在批次中出现 >=2 次时全部拦截跳过，绝不允许覆盖丢数据
        batch_dst_counts: dict[str, int] = {}
        for it in ordered:
            act_chk = str(it.get("action") or "")
            if act_chk not in ("rename_only", "move", "merge"):
                continue
            sp_chk = _norm_root(it.get("src_path") or "")
            dp_chk = _norm_root(it.get("dst_path") or "")
            if sp_chk and dp_chk and sp_chk != dp_chk:
                batch_dst_counts[dp_chk] = batch_dst_counts.get(dp_chk, 0) + 1
        claimed_dst_paths: set[str] = set()
        sidecar_source_entries_cache: dict[str, list[dict[str, Any]]] = {}

        total_actionable = max(1, len(actionable))
        done_actionable = 0
        _update_repair_job(
            job_id,
            stage="apply",
            done=0,
            total=len(actionable),
            message=f"开始执行库内重整（共 {len(actionable)} 个文件）...",
        )
        for it in ordered:
            act = str(it.get("action") or "")
            src_fid = str(it.get("src_fid") or "").strip()
            src_path = _norm_root(it.get("src_path") or "")
            dst_path = _norm_root(it.get("dst_path") or "")
            if act == "same":
                unchanged += 1
                continue
            if act == "scrape_only":
                done_actionable += 1
                if dst_path:
                    scrape_target_paths.append(dst_path)
                if dry_run:
                    planned += 1
                else:
                    executed_records.append(
                        {
                            "src_fid": src_fid,
                            "dst_fid": src_fid,
                            "src_path": src_path,
                            "dst_path": dst_path or src_path,
                            "old_name": posixpath.basename(src_path),
                            "new_name": posixpath.basename(dst_path or src_path),
                            "action": "scrape_only",
                            "status": "scrape_queued",
                        }
                    )
                continue
            if act not in ("rename_only", "move", "merge"):
                skipped += 1
                continue

            # 优雅取消检查：安全停在当前文件之前，已执行部分完整入账
            if cancel_event is not None and cancel_event.is_set():
                cancelled_early = True
                errors.append(f"用户已安全停止（已完成 {moved + renamed}/{len(actionable)}，已执行项均已保留台账可回滚）")
                break

            done_actionable += 1
            cur_basename = posixpath.basename(src_path) if src_path else src_fid
            msg_step = f"正在整理 {done_actionable}/{total_actionable}：{cur_basename}"
            hb_apply.beat("apply", progress=msg_step, done=done_actionable, total=total_actionable)
            _update_repair_job(
                job_id,
                stage="apply",
                done=done_actionable,
                total=total_actionable,
                current_file=cur_basename,
                moved=moved,
                renamed=renamed,
                failed=failed,
                message=msg_step,
            )

            if not src_fid or not src_path or not dst_path or src_path == dst_path:
                skipped += 1
                continue
            dst_allowed = _is_within_root(dst_path, root_norm) or (
                bool(target_dir_norm) and _is_within_root(dst_path, str(target_dir_norm))
            )
            if not _is_within_root(src_path, root_norm) or not dst_allowed:
                if dry_run:
                    skipped += 1
                else:
                    failed += 1
                errors.append(f"路径越界已拒绝：{src_path} → {dst_path}")
                continue
            if batch_dst_counts.get(dst_path, 0) >= 2 or dst_path in claimed_dst_paths:
                if dry_run:
                    skipped += 1
                else:
                    failed += 1
                conflicts += 1
                errors.append(f"目标名冲突（安全跳过，共 {max(2, batch_dst_counts.get(dst_path, 0))} 个源文件指向同一目标）：{src_path} → {dst_path}")
                continue
            if dry_run:
                planned += 1
                executed_records.append(
                    {
                        "src_fid": src_fid,
                        "src_path": src_path,
                        "dst_path": dst_path,
                        "action": act,
                        "status": "planned",
                    }
                )
                continue

            src_dir = posixpath.dirname(src_path)
            dst_dir = posixpath.dirname(dst_path)
            old_name = posixpath.basename(src_path)
            new_name = posixpath.basename(dst_path)
            try:
                target_dir_fid = applier.ensure_dir_path(adapter, dst_dir, dir_cache, create=True)
                if not target_dir_fid:
                    raise RuntimeError(f"无法确保目标目录存在：{dst_dir}")
                if target_dir_fid not in dir_existing_names_cache:
                    dir_existing_names_cache[target_dir_fid] = set(
                        applier.list_dir_names(adapter, target_dir_fid, only_files=True) or ()
                    )
                existing_names = dir_existing_names_cache[target_dir_fid]
                if new_name in existing_names and not (dst_dir == src_dir and new_name == old_name):
                    skipped += 1
                    conflicts += 1
                    errors.append(f"目标已存在同名文件（安全不覆盖）：{dst_path}")
                    continue

                # D-43: 移动前先校验 supports_move，防止先改名成功但后续不支持移动导致原地残留
                if dst_dir != src_dir and getattr(adapter, "supports_move", True) is False:
                    raise RuntimeError("该网盘不支持移动，请改用转存直落")

                cur_fid = src_fid
                if new_name != old_name:
                    r_ren = _call_drive_write_with_backoff(
                        adapter.rename, cur_fid, new_name, cancel_event=cancel_event
                    )
                    if isinstance(r_ren, dict) and r_ren.get("code") not in (None, 0, "0"):
                        raise RuntimeError(f"rename code={r_ren.get('code')} {r_ren.get('message') or ''}".strip())
                    rdata = r_ren.get("data") if isinstance(r_ren, dict) else None
                    if isinstance(rdata, dict) and rdata.get("fid"):
                        cur_fid = str(rdata["fid"])

                if dst_dir != src_dir:
                    r_mv = _call_drive_write_with_backoff(
                        adapter.move_files, [cur_fid], target_dir_fid, cancel_event=cancel_event
                    )
                    if isinstance(r_mv, dict) and r_mv.get("code") not in (None, 0, "0"):
                        raise RuntimeError(f"move_files code={r_mv.get('code')} {r_mv.get('message') or ''}".strip())
                    verified, verify_err = applier.verify_move_landed(
                        adapter,
                        target_dir_fid,
                        moved_fid=cur_fid,
                        expected_name=new_name,
                    )
                    if not verified:
                        raise RuntimeError(verify_err)
                    moved += 1
                    moved_src_dirs.append(src_dir)
                else:
                    renamed += 1
                    existing_names.discard(old_name)

                existing_names.add(new_name)
                # v2.42.0: 伴随字幕同步跟随移动/重命名
                try:
                    applier.move_companion_sidecars(
                        adapter,
                        source_dir=src_dir,
                        video_origin_name=old_name,
                        video_target_name=new_name,
                        rel_dir="",
                        target_root=dst_dir if dst_dir != src_dir else src_dir,
                        conflict_policy="skip",
                        dir_cache=dir_cache,
                        in_place=(dst_dir == src_dir),
                        source_entries_cache=sidecar_source_entries_cache,
                    )
                except Exception as sub_exc:
                    logger.warning("library_repair sidecar sync warning path=%s: %s", src_path, sub_exc)
                consecutive_failures = 0
                claimed_dst_paths.add(dst_path)
                if eff_do_scrape:
                    scrape_target_paths.append(dst_path)
                executed_records.append(
                    {
                        "src_fid": src_fid,
                        "dst_fid": cur_fid,
                        "src_path": src_path,
                        "dst_path": dst_path,
                        "old_name": old_name,
                        "new_name": new_name,
                        "action": act,
                        "status": "applied",
                    }
                )
                db.commit()
                if enable_pacing and done_actionable < total_actionable:
                    if _sleep_cancelable(random.uniform(pacing_min, pacing_max), cancel_event):
                        cancelled_early = True
                        errors.append(f"用户已安全停止（已完成 {moved + renamed}/{len(actionable)}，已执行项均已保留台账可回滚）")
                        break
            except _LibraryRepairCancelled:
                cancelled_early = True
                errors.append(f"用户已安全停止（已完成 {moved + renamed}/{len(actionable)}，已执行项均已保留台账可回滚）")
                break
            except Exception as exc:
                failed += 1
                consecutive_failures += 1
                errors.append(f"{src_path} → {dst_path}: {exc}")
                if consecutive_failures >= circuit_limit:
                    circuit_broken = True
                    errors.append(
                        f"已触发连续失败熔断（连续失败 {consecutive_failures} 次），提前终止剩余任务以防风控；已完成 {moved + renamed} 项已落台账可回滚"
                    )
                    logger.warning(
                        "library_repair apply circuit breaker triggered root=%s consecutive_failures=%d done=%d/%d",
                        root_norm,
                        consecutive_failures,
                        done_actionable,
                        total_actionable,
                    )
                    break

        cleaned_dirs: list[str] = []
        if cleanup_empty_dirs and moved_src_dirs and not dry_run:
            hb_apply.beat("cleanup_dirs", progress="正在清理空源目录...", done=done_actionable, total=total_actionable)
            _update_repair_job(
                job_id,
                stage="cleanup_dirs",
                done=done_actionable,
                total=total_actionable,
                moved=moved,
                renamed=renamed,
                failed=failed,
                message="正在清理移动后产生的空源目录...",
            )
            cleaned_dirs = applier.clean_empty_dirs(
                adapter,
                source_root=root_norm,
                dir_paths=moved_src_dirs,
                local=False,
                clean_sidecar_only=True,
            )

        strm_result: dict[str, Any] = {}
        need_strm_rebuild = (not dry_run) and (
            (refresh_strm and (moved + renamed) > 0)
            or (eff_do_scrape and bool(scrape_target_paths) and refresh_strm)
        )
        if need_strm_rebuild:
            hb_apply.beat("refresh_strm", progress="正在刷新网盘缓存并重建 STRM...", done=done_actionable, total=total_actionable)
            _update_repair_job(
                job_id,
                stage="refresh_strm",
                done=done_actionable,
                total=total_actionable,
                moved=moved,
                renamed=renamed,
                failed=failed,
                message="正在刷新网盘缓存并同步 STRM...",
            )
            try:
                extra_dirs = [target_dir_norm] if target_dir_norm else None
                strm_result = _refresh_cache_and_rebuild_strm(
                    db,
                    account_id=acc_id,
                    root_norm=root_norm,
                    extra_refresh_dirs=extra_dirs,
                    trigger="library_repair",
                    adapter_override=adapter_override,
                )
            except Exception as exc:
                strm_result = {"ok": False, "error": str(exc)}

        scrape_result: dict[str, Any] = {}
        scraped_count = 0
        if eff_do_scrape and scrape_target_paths and not dry_run and not cancelled_early:
            hb_apply.beat("scrape", progress="正在精准重新刮削所选文件夹 NFO 与海报...", done=done_actionable, total=total_actionable)
            _update_repair_job(
                job_id,
                stage="scrape",
                done=done_actionable,
                total=total_actionable,
                moved=moved,
                renamed=renamed,
                failed=failed,
                message=f"正在重新刮削所选文件夹（{len(scrape_target_paths)} 个目标）...",
            )
            try:
                scrape_result = _run_scoped_strm_scrape(
                    db,
                    target_paths=scrape_target_paths,
                    overwrite=eff_scrape_overwrite,
                    download_images=download_images,
                )
                scraped_count = int(scrape_result.get("scraped") or 0)
                if not scrape_result.get("ok") and scrape_result.get("message"):
                    errors.append(f"重新刮削：{scrape_result.get('message')}")
            except Exception as exc:
                scrape_result = {"ok": False, "error": str(exc), "message": str(exc)}
                errors.append(f"重新刮削异常：{exc}")

        emby_refresh_result: dict[str, Any] = {}
        if refresh_emby and not dry_run and ((moved + renamed + scraped_count) > 0):
            hb_apply.beat("refresh_emby", progress="正在通知媒体服务器刷新...", done=done_actionable, total=total_actionable)
            # v2.42.0: 双路径通知媒体库刷新（旧路径清残留 + 新路径扫新片）
            refresh_paths: list[str] = []
            seen_refresh: set[str] = set()
            for p in scrape_target_paths:
                if p and p not in seen_refresh:
                    seen_refresh.add(p)
                    refresh_paths.append(p)
            for rec in executed_records:
                for key in ("src_path", "dst_path"):
                    val = str(rec.get(key) or "").strip()
                    if val and val not in seen_refresh:
                        seen_refresh.add(val)
                        refresh_paths.append(val)
            emby_refresh_result = _refresh_emby_targets(
                db,
                paths=refresh_paths,
            )

        strm_ok = True
        if need_strm_rebuild:
            if not isinstance(strm_result, dict) or not bool(strm_result.get("ok", True)):
                strm_ok = False
                strm_err = str((strm_result or {}).get("error") or (strm_result or {}).get("message") or "STRM 重建失败")
                errors.append(f"STRM 重建：{strm_err}")
            if isinstance(strm_result, dict) and strm_result.get("cache_refresh_error"):
                strm_ok = False
                errors.append(f"网盘目录缓存刷新失败：{strm_result.get('cache_refresh_error')}")

        emby_ok = True
        need_emby_refresh = bool(refresh_emby and not dry_run and ((moved + renamed + scraped_count) > 0))
        if need_emby_refresh:
            if not isinstance(emby_refresh_result, dict):
                emby_ok = False
                errors.append("媒体库刷新：返回结果异常")
            else:
                emby_failed = int(emby_refresh_result.get("failed") or 0)
                explicit_ok = emby_refresh_result.get("ok")
                if explicit_ok is False or emby_failed > 0 or bool(emby_refresh_result.get("error")):
                    emby_ok = False
                    emby_err = str(
                        emby_refresh_result.get("error")
                        or emby_refresh_result.get("message")
                        or (f"媒体库刷新部分失败（failed={emby_failed}）" if emby_failed > 0 else "媒体库刷新失败")
                    )
                    errors.append(f"媒体库刷新：{emby_err}")

        elapsed_ms = int((time.monotonic() - started) * 1000)
        suffix_tag = ""
        if cancelled_early:
            suffix_tag = "（已安全停止）"
        elif circuit_broken:
            suffix_tag = "（已触发连续失败熔断）"
        scrape_ok = (not eff_do_scrape) or (not scrape_target_paths) or bool(scrape_result.get("ok", True))
        all_steps_ok = (failed == 0) and (not circuit_broken) and scrape_ok and strm_ok and emby_ok
        batch_status = (
            "aborted"
            if cancelled_early
            else (
                "success"
                if all_steps_ok
                else ("partial" if (moved + renamed + planned + scraped_count) > 0 else "failed")
            )
        )
        scrape_part = f" / 刮削 {scraped_count}" if eff_do_scrape else ""
        summary_text = (
            f"库内重整预演完成：计划执行 {planned} / 无需变更 {unchanged} / 跳过 {skipped} / 失败 {failed}"
            if dry_run
            else f"库内重整完成{suffix_tag}：移动 {moved} / 改名 {renamed}{scrape_part} / 无需变更 {unchanged} / 跳过 {skipped} / 失败 {failed}"
        )
        batch_log = operation_logs.write_operation_log(
            db,
            module="library_repair",
            action="apply",
            status=batch_status,
            trigger="manual",
            target_type="library",
            target_id=str(acc_id),
            target_name=root_norm,
            duration_ms=elapsed_ms,
            summary=summary_text,
            detail={
                "root": root_norm,
                "target_dir": target_dir_norm,
                "account_id": acc_id,
                "account_name": acc_name,
                "plan_id": plan_id,
                "dry_run": bool(dry_run),
                "do_scrape": bool(eff_do_scrape),
                "scrape_overwrite": bool(eff_scrape_overwrite),
                "planned": planned,
                "unchanged": unchanged,
                "moved": moved,
                "renamed": renamed,
                "scraped": scraped_count,
                "skipped": skipped,
                "failed": failed,
                "conflicts": conflicts,
                "cancelled": cancelled_early,
                "circuit_broken": circuit_broken,
                "cleaned_empty_dirs": cleaned_dirs,
                "records": executed_records,
                "strm": strm_result,
                "scrape": scrape_result,
                "emby_refresh": emby_refresh_result,
                "errors": errors[:30],
            },
        )
        db.commit()
        batch_id_val = int(batch_log) if isinstance(batch_log, int) else (int(batch_log.id) if getattr(batch_log, "id", None) is not None else 0)
        return {
            "ok": all_steps_ok and not cancelled_early,
            "status": batch_status,
            "dry_run": bool(dry_run),
            "batch_id": batch_id_val,
            "planned": planned,
            "unchanged": unchanged,
            "moved": moved,
            "renamed": renamed,
            "scraped": scraped_count,
            "skipped": skipped,
            "failed": failed,
            "conflicts": conflicts,
            "cancelled": cancelled_early,
            "circuit_broken": circuit_broken,
            "cleaned_empty_dirs": cleaned_dirs,
            "strm": strm_result,
            "scrape": scrape_result,
            "emby_refresh": emby_refresh_result,
            "errors": errors[:30],
            "elapsed_ms": elapsed_ms,
        }
    finally:
        with _REPAIR_LOCK:
            _ACTIVE_ROOTS.pop(root_norm, None)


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

    def _worker() -> None:
        with SessionLocal() as bg_db:
            try:
                res = preview_library_repair(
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

    _REPAIR_EXECUTOR.submit(_worker)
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
    adapter_override: Any = None,
    max_consecutive_failures: int = _CONSECUTIVE_FAILURE_CIRCUIT_LIMIT,
) -> dict[str, Any]:
    """提交异步后台执行任务到有界线程池，立即返回 job_id（提交前同步校验上限与互斥锁）。"""
    from app.core.errors import bad_request, conflict
    from app.db.session import SessionLocal

    root_norm = _norm_root(root)
    plan_items: list[dict[str, Any]] = []
    plan_target_dir: str | None = None
    if plan_id:
        plan_row = db.get(OperationLog, int(plan_id))
        if plan_row is None or plan_row.module != "library_repair":
            raise bad_request("LIBRARY_REPAIR_PLAN_NOT_FOUND", "指定的预览计划不存在")
        pdetail = operation_logs.safe_load_detail_json(plan_row.detail_json)
        if pdetail.get("_corrupted") and items is None:
            raise bad_request(
                "LIBRARY_REPAIR_PLAN_CORRUPTED",
                "历史预览计划明细因早期超长截断已损坏，请重新执行一次「预览重整」后再应用",
            )
        root_norm = _norm_root(pdetail.get("root") or root_norm)
        plan_target_dir = pdetail.get("target_dir")
        account_id = account_id or pdetail.get("account_id")
        account_name = account_name or pdetail.get("account_name")
        plan_items = list(pdetail.get("items") or [])
    if items is not None:
        plan_items = list(items)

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

    def _worker() -> None:
        with SessionLocal() as bg_db:
            try:
                res = apply_library_repair(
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

    _REPAIR_EXECUTOR.submit(_worker)
    return {
        "ok": True,
        "accepted": True,
        **get_library_repair_job(job_id),
    }


def list_repair_runs(db: Session, *, limit: int = 30) -> list[dict[str, Any]]:
    rows = list(
        db.scalars(
            select(OperationLog)
            .where(OperationLog.module == "library_repair", OperationLog.action.in_(("apply", "rollback")))
            .order_by(desc(OperationLog.id))
            .limit(max(1, min(int(limit or 30), 200)))
        ).all()
    )
    out: list[dict[str, Any]] = []
    for row in rows:
        detail = operation_logs.safe_load_detail_json(row.detail_json)
        out.append(
            {
                "batch_id": int(row.id),
                "action": row.action,
                "status": row.status,
                "root": detail.get("root") or row.target_name or "/媒体库",
                "account_name": detail.get("account_name") or "",
                "moved": int(detail.get("moved") or 0),
                "renamed": int(detail.get("renamed") or 0),
                "skipped": int(detail.get("skipped") or 0),
                "failed": int(detail.get("failed") or 0),
                "summary": row.summary or "",
                "rolled_back": bool(detail.get("rolled_back", False)),
                "created_at": row.started_at.isoformat() if row.started_at else None,
            }
        )
    return out


def get_repair_run_detail(db: Session, batch_id: int) -> dict[str, Any]:
    from app.core.errors import not_found

    row = db.get(OperationLog, int(batch_id))
    if row is None or row.module != "library_repair":
        raise not_found("LIBRARY_REPAIR_RUN_NOT_FOUND", "重整批次不存在")
    detail = operation_logs.safe_load_detail_json(row.detail_json)
    return {
        "batch_id": int(row.id),
        "action": row.action,
        "status": row.status,
        "summary": row.summary or "",
        "created_at": row.started_at.isoformat() if row.started_at else None,
        **detail,
    }


def rollback_library_repair(db: Session, batch_id: int, *, refresh_strm: bool = True, adapter_override: Any = None) -> dict[str, Any]:
    """F-062 回滚：按批次记录逆序将文件还原回原路径。"""
    from app.core.errors import bad_request, not_found

    row = db.get(OperationLog, int(batch_id))
    if row is None or row.module != "library_repair" or row.action != "apply":
        raise not_found("LIBRARY_REPAIR_RUN_NOT_FOUND", "重整执行批次不存在")
    detail = operation_logs.safe_load_detail_json(row.detail_json)
    if detail.get("_corrupted"):
        raise bad_request("LIBRARY_REPAIR_LOG_CORRUPTED", "该历史重整批次日志已损坏，无法自动回滚")
    if detail.get("rolled_back"):
        raise bad_request("LIBRARY_REPAIR_ALREADY_ROLLED_BACK", "该重整批次此前已回滚")
    records = list(detail.get("records") or [])
    if not records:
        return {"ok": True, "batch_id": batch_id, "restored": 0, "failed": 0, "errors": []}

    if adapter_override is not None:
        adapter = adapter_override
    else:
        _, adapter = _pick_account_and_adapter(db, account_id=detail.get("account_id"), account_name=detail.get("account_name"))

    restored = 0
    failed = 0
    errors: list[str] = []
    dir_cache: dict[str, str] = {}
    drive_type = str(detail.get("drive_type") or getattr(adapter, "DRIVE_TYPE", "") or "").strip().lower()
    pace_range = _DRIVE_WRITE_PACING.get(drive_type, _DEFAULT_WRITE_PACING)
    consecutive_failures = 0
    circuit_broken = False
    ops_done = 0

    for rec in reversed(records):
        if consecutive_failures >= _CONSECUTIVE_FAILURE_CIRCUIT_LIMIT:
            circuit_broken = True
            errors.append(
                f"连续回滚失败达 {_CONSECUTIVE_FAILURE_CIRCUIT_LIMIT} 次，已触发风控熔断中止剩余项"
            )
            break
        if ops_done > 0 and os.getenv("XXM_TESTING") != "1":
            time.sleep(random.uniform(*pace_range))
        src_path = _norm_root(rec.get("src_path") or "")
        dst_path = _norm_root(rec.get("dst_path") or "")
        fid = str(rec.get("dst_fid") or rec.get("src_fid") or "").strip() or applier.resolve_fid_with_fallback(adapter, dst_path)
        if not fid:
            failed += 1
            consecutive_failures += 1
            errors.append(f"找不到待回滚文件：{dst_path}")
            continue
        orig_dir = posixpath.dirname(src_path)
        orig_name = posixpath.basename(src_path)
        cur_dir = posixpath.dirname(dst_path)
        cur_name = posixpath.basename(dst_path)
        try:
            orig_dir_fid = applier.ensure_dir_path(adapter, orig_dir, dir_cache, create=True)
            if not orig_dir_fid:
                raise RuntimeError(f"无法恢复原目录：{orig_dir}")
            cur_fid = fid
            if cur_name != orig_name:
                r_ren = _call_drive_write_with_backoff(adapter.rename, cur_fid, orig_name)
                rdata = r_ren.get("data") if isinstance(r_ren, dict) else None
                if isinstance(rdata, dict) and rdata.get("fid"):
                    cur_fid = str(rdata["fid"])
            if cur_dir != orig_dir:
                r_mv = _call_drive_write_with_backoff(adapter.move_files, [cur_fid], orig_dir_fid)
                if isinstance(r_mv, dict) and r_mv.get("code") not in (None, 0, "0"):
                    raise RuntimeError(f"move_files code={r_mv.get('code')}")
            restored += 1
            ops_done += 1
            consecutive_failures = 0
            db.commit()
        except Exception as exc:
            failed += 1
            ops_done += 1
            consecutive_failures += 1
            errors.append(f"{dst_path} → {src_path}: {exc}")

    detail["rolled_back"] = (failed == 0) and (not circuit_broken)
    detail["rolled_back_at"] = datetime.now(timezone.utc).isoformat()
    row.detail_json = json.dumps(detail, ensure_ascii=False)

    strm_result: dict[str, Any] = {}
    if refresh_strm and restored > 0:
        try:
            strm_result = _refresh_cache_and_rebuild_strm(
                db,
                account_id=detail.get("account_id"),
                root_norm=_norm_root(detail.get("root") or "/媒体库"),
                trigger="library_repair_rollback",
                adapter_override=adapter_override,
            )
        except Exception as exc:
            strm_result = {"ok": False, "error": str(exc)}

    operation_logs.write_operation_log(
        db,
        module="library_repair",
        action="rollback",
        status="success" if failed == 0 else "partial",
        trigger="manual",
        target_type="library",
        target_id=str(batch_id),
        target_name=str(detail.get("root") or "/媒体库"),
        summary=f"库内重整回滚 #{batch_id}：还原 {restored} / 失败 {failed}",
        detail={"source_batch_id": batch_id, "restored": restored, "failed": failed, "errors": errors[:20], "strm": strm_result},
    )
    db.commit()
    return {"ok": failed == 0, "batch_id": batch_id, "restored": restored, "failed": failed, "errors": errors[:20], "strm": strm_result}
