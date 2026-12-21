"""v2.58.0 (P3-1 + API-1): STRM 同步 5 阶段编排子模块（从 dl302_strm.run_strm_sync 薄拆）。

阶段划分：
1. `stage1_select_accounts`: 过滤启用且已配扫描目录的账号并分离纯播放号；
2. `stage2_refresh_accounts_cache`: 多账号并行/串行前置刷盘、ETA 进度聚合、锁忙与归零断崖收集；
3. `stage3_prepare_prune_and_entries`: 孤儿清理降级守卫（含 `cliff_drop_frozen`）、子集谓词与流式候选准备；
4. `stage4_write_strm_files`: `write_gate` 流式并发写盘与写盘中途安全暂停收口；
5. `stage5_finalize_sync_result`: 完整性核验报告、摘要拼接、落库水位、302 预热、伴随钩子与运行日志。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
import logging
from pathlib import Path
import threading
import time
from typing import Any, Callable, Iterable
from urllib.parse import urlparse

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.strm_sync_state import StrmSyncState

logger = logging.getLogger(__name__)


def _facade():
    from app.services import dl302_strm

    return dl302_strm


@dataclass
class RefreshStageOutcome:
    scanned_dirs: int = 0
    scanned_files: int = 0
    pending_dirs_total: int = 0
    refresh_failed_dirs: int = 0
    refresh_failed_dir_paths: list[str] = field(default_factory=list)
    refresh_recovered_failed_dirs: int = 0
    cliff_frozen_dirs: int = 0
    cliff_frozen_paths: list[str] = field(default_factory=list)
    cache_refreshed: bool = False
    refresh_errors: list[str] = field(default_factory=list)
    skipped_static_accounts: list[str] = field(default_factory=list)
    scan_incomplete: bool = False
    busy_errors: int = 0
    paused_by_user: bool = False
    early_return: dict[str, Any] | None = None


@dataclass
class StreamPrepOutcome:
    effective_mode: str
    effective_prune: bool
    prune_downgraded_reason: str | None
    protected_keys: set[str] | None
    prune_predicate: Any
    pre_unsafe_prune_reasons: list[str]
    use_streaming: bool
    sync_stream_entries: Iterable[tuple[str, str]] | None
    sync_legacy_tree: dict[str, str] | None
    sync_tree_stats: dict[str, Any]
    estimated_candidates: int
    since_dt: datetime | None


def stage1_select_accounts(
    db: Session,
    *,
    config: dict[str, Any],
    account_ids: list[int] | None,
    include_staging: bool,
    sync_mode: str,
    dry_run: bool,
) -> tuple[list[Any], list[Any], list[str], dict[str, Any] | None]:
    """阶段 1：筛选本次同步涉及的已配置扫描路径账号，过滤未配置目录的纯播放号。"""
    fac = _facade()
    all_accounts = fac.list_strm_source_accounts(db)
    all_configured_accounts = [
        a for a in all_accounts
        if fac.list_account_strm_sources(config, a, include_staging=bool(include_staging))
    ]
    if account_ids:
        id_set = {int(i) for i in account_ids}
        selected_raw = [a for a in all_accounts if int(a.id) in id_set]
    else:
        selected_raw = list(all_accounts)
    accounts = [
        a for a in selected_raw
        if fac.list_account_strm_sources(config, a, include_staging=bool(include_staging))
    ]
    skipped_unconfigured_accounts = [
        str(a.name or f"#{a.id}")
        for a in selected_raw
        if a not in accounts
    ]
    if selected_raw and not accounts:
        early = {
            "ok": False,
            "mode": sync_mode,
            "dry_run": bool(dry_run),
            "reason": "no_scan_path",
            "skipped_unconfigured_accounts": skipped_unconfigured_accounts,
            "message": "所选网盘账号均未配置默认媒体库/STRM 扫描目录（纯播放号自动跳过，不会扫根目录），请先前往「网盘账号」配置扫描目录",
        }
        return all_configured_accounts, accounts, skipped_unconfigured_accounts, early
    return all_configured_accounts, accounts, skipped_unconfigured_accounts, None


def stage2_refresh_accounts_cache(
    db: Session,
    *,
    accounts: list[Any],
    sync_mode: str,
    dry_run: bool,
    root_dir: str,
    trigger: str,
    refresh_first: bool,
    effective_skip_static: bool,
    eff_concurrency: int,
    include_staging: bool,
    request_interval_sec: float | None,
    force_empty_overwrite: bool,
    started_mono: float,
    hb: Any,
    emit_progress: Callable[[dict[str, Any]], None],
    cancel_event: threading.Event | None,
) -> RefreshStageOutcome:
    """阶段 2：多账号并行/串行前置缓存刷新、实时 ETA 汇总、锁忙/断崖冻结与中途暂停收口。"""
    fac = _facade()
    out = RefreshStageOutcome()
    emit_progress(
        {
            "stage": "refresh_cache" if (refresh_first and accounts) else "build_tree",
            "accounts_total": len(accounts),
            "accounts_done": 0,
            "scanned_dirs": 0,
            "pending_dirs": 0,
            "cached_items": 0,
            "message": f"准备同步 {len(accounts)} 个网盘账号...",
        }
    )
    if not (refresh_first and accounts):
        return out

    from app.services.lsdir_engine.scan_checkpoint_state import complete_strm_full_scan
    from app.services.drive_account_lsdir_cache import get_drive_account_lsdir_cache_subtree_stats
    from app.services.drive_account_lsdir_scan import (
        load_lsdir_scan_state, DriveAccountLsdirScanBusyError,
        extract_dl302_cache_base_paths,
        extract_dl302_static_cache_base_path,
        is_account_scan_running,
        refresh_drive_account_lsdir_paths,
        scan_is_complete,
    )
    from app.services.drive_account_lsdir_static_state import (
        get_lsdir_checkpoint_summary,
        load_static_scan_state,
    )

    acc_snapshots: list[dict[str, Any]] = []
    for acc in accounts:
        aid = int(acc.id)
        raw_strm_roots = list(fac.extract_account_media_base_paths(acc))
        strm_roots = (
            raw_strm_roots
            if include_staging
            else [p for p in raw_strm_roots if not fac.is_staging_path(p)]
        )
        if not strm_roots:
            continue
        static_root = extract_dl302_static_cache_base_path(acc)
        dynamic_roots = list(extract_dl302_cache_base_paths(acc))
        cnt = int(
            db.execute(
                select(func.count()).select_from(DriveAccountLsdirCache).where(
                    DriveAccountLsdirCache.account_id == aid
                )
            ).scalar()
            or 0
        )
        static_cache_files = 0
        if static_root:
            st_stats = get_drive_account_lsdir_cache_subtree_stats(db, account_id=aid, full_path=static_root)
            static_cache_files = int(st_stats.get("entry_total") or 0)
        acc_snapshots.append(
            {
                "id": aid,
                "name": str(acc.name or f"#{aid}"),
                "drive_type": str(acc.drive_type or ""),
                "strm_roots": strm_roots,
                "dynamic_roots": dynamic_roots,
                "static_root": static_root,
                "cache_count": cnt,
                "static_cache_count": static_cache_files,
            }
        )
    progress_lock = threading.Lock()
    per_acc_progress: dict[int, dict[str, Any]] = {}
    accounts_done_count = 0

    def _aggregate_progress(curr_acc_name: str, curr_path: str) -> None:
        with progress_lock:
            tot_scanned = sum(int(v.get("scanned_dirs") or 0) for v in per_acc_progress.values())
            tot_pending = sum(int(v.get("pending_dirs") or 0) for v in per_acc_progress.values())
            tot_items = sum(int(v.get("cached_items") or 0) for v in per_acc_progress.values())
            resumed_any = any(bool(v.get("resumed")) for v in per_acc_progress.values())
            rl_events = sum(int(v.get("rate_limited_events") or 0) for v in per_acc_progress.values())
            latest_rps = 0.0
            for v in per_acc_progress.values():
                if float(v.get("rps") or 0.0) > 0:
                    latest_rps = float(v.get("rps") or 0.0)
            done_cnt = accounts_done_count
        denom = max(1, tot_scanned + tot_pending)
        est_pct = min(85, int(round((tot_scanned / denom) * 85))) if tot_scanned > 0 else 2
        elapsed_s = max(0.1, time.monotonic() - started_mono)
        eta_sec: int | None = None
        eta_basis = ""
        if tot_scanned >= 1 and tot_pending > 0 and elapsed_s >= 0.8:
            raw_rate = tot_scanned / elapsed_s
            eff_rate = (
                raw_rate
                if tot_scanned >= 3
                else (max(0.15, (raw_rate + latest_rps * 0.7) / 2.0) if latest_rps > 0 else raw_rate)
            )
            scan_rem = tot_pending / max(0.1, eff_rate)
            est_total_files = max(tot_items, int(tot_items * (denom / max(1, tot_scanned))))
            write_rem = est_total_files / 3500.0
            eta_sec = max(1, int(round(scan_rem + write_rem)))
            eta_basis = "scan_live"
        elif tot_pending == 0 and tot_items > 0:
            eta_sec = max(1, int(round(tot_items / 3500.0)))
            eta_basis = "write_est"
        emit_progress(
            {
                "stage": "refresh_cache",
                "accounts_total": len(acc_snapshots),
                "accounts_done": done_cnt,
                "current_account": curr_acc_name,
                "current_path": curr_path,
                "scanned_dirs": tot_scanned,
                "pending_dirs": tot_pending,
                "cached_items": tot_items,
                "current_rps": round(latest_rps, 3),
                "rate_limited_events": rl_events,
                "resumed_from_checkpoint": resumed_any,
                "percent": est_pct,
                "eta_seconds": eta_sec,
                "eta_basis": eta_basis,
                "message": f"正在扫盘 [{curr_acc_name}]：{curr_path or '/'}（已扫 {tot_scanned} 目录 / 队列剩 {tot_pending} / 已缓存 {tot_items} 项）",
            }
        )

    def _refresh_one_account(acc_snap: dict[str, Any]) -> dict[str, Any]:
        nonlocal accounts_done_count
        acc_id = int(acc_snap["id"])
        acc_name = str(acc_snap["name"])
        acc_dtype = str(acc_snap["drive_type"])
        res_local: dict[str, Any] = {
            "scanned_dirs": 0,
            "scanned_files": 0,
            "pending_dirs": 0,
            "failed_dirs": 0,
            "failed_dir_paths": [],
            "recovered_failed_dirs": 0,
            "cliff_frozen_dirs": 0,
            "cliff_frozen_paths": [],
            "errors": [],
            "incomplete": False,
            "refreshed": False,
            "paused": False,
            "skipped_static": False,
        }
        if cancel_event is not None and cancel_event.is_set():
            res_local["paused"] = True
            return res_local
        strm_roots = list(acc_snap.get("strm_roots") or [])
        dynamic_roots = list(acc_snap["dynamic_roots"])
        static_root = acc_snap["static_root"]
        static_cache_count = int(acc_snap.get("static_cache_count") or 0)
        cp_summary = get_lsdir_checkpoint_summary(acc_id, acc_dtype)
        has_unfinished_cp = cp_summary is not None
        if is_account_scan_running(acc_id):
            res_local["incomplete"] = True
            res_local["errors"].append(
                f"{acc_name}: 该账号当前正在后台刷新目录缓存（本次仅读取已落库部分缓存），请待后台首扫完成后重新全量同步"
            )
            with progress_lock:
                accounts_done_count += 1
            return res_local

        # Snapshots without STRM roots are excluded above.
        refresh_roots = strm_roots
        allow_static_here = sync_mode == "full" and not effective_skip_static
        if static_root and strm_roots == [static_root]:
            static_st = load_static_scan_state(acc_id, acc_dtype) or {}
            static_done = (
                str(static_st.get("status") or "").strip().lower() == "completed"
                and str(static_st.get("static_path") or "").strip() == static_root
                and static_cache_count > 0 and not has_unfinished_cp
            )
            if effective_skip_static and static_done:
                res_local["skipped_static"] = True
                with progress_lock:
                    accounts_done_count += 1
                emit_progress({
                    "stage": "refresh_cache", "accounts_total": len(acc_snapshots),
                    "accounts_done": accounts_done_count, "current_account": acc_name,
                    "message": f"[{acc_name}] 静态归档库（{static_root}）已完成首扫，增量模式跳过重扫直接复用缓存",
                })
                return res_local
            allow_static_here = True
        elif static_root and static_cache_count == 0:
            allow_static_here = True

        def _on_acc_progress(*p_args: Any) -> None:
            if len(p_args) == 1 and isinstance(p_args[0], dict):
                p_dict = p_args[0]
                s_dirs = int(p_dict.get("scanned_dirs") or 0)
                p_q = int(p_dict.get("pending_dirs") or 0)
                c_items = int(p_dict.get("cached_items") or 0)
                cur_path = str(p_dict.get("current_path") or "")
                rps_v = 0.0
                rl_v = 0
                resumed_v = False
            elif len(p_args) >= 3:
                st_obj, cur_path_raw, pending_q_raw = p_args[0], p_args[1], p_args[2]
                s_dirs = int(getattr(st_obj, "scanned_dirs", 0) or 0)
                c_items = int(getattr(st_obj, "cached_items", 0) or 0)
                cur_path = str(cur_path_raw or "")
                try:
                    p_q = int(pending_q_raw or 0)
                except (TypeError, ValueError):
                    p_q = 0
                rps_v = float(getattr(st_obj, "final_rps", 0.0) or 0.0)
                rl_v = int(getattr(st_obj, "rate_limited_events", 0) or 0)
                resumed_v = bool(getattr(st_obj, "resumed_from_checkpoint", False))
            else:
                return
            with progress_lock:
                per_acc_progress[acc_id] = {
                    "scanned_dirs": s_dirs,
                    "pending_dirs": p_q,
                    "cached_items": c_items,
                    "rps": rps_v,
                    "rate_limited_events": rl_v,
                    "resumed": resumed_v,
                }
            hb.beat(f"refresh:{acc_name}", progress=f"已扫 {s_dirs} / 队列 {p_q}")
            _aggregate_progress(acc_name, cur_path)

        previous = load_lsdir_scan_state(acc_id, acc_dtype)
        covered = set()
        for savepath in refresh_roots:
            if cancel_event is not None and cancel_event.is_set():
                res_local["paused"] = True
                break
            try:
                refresh_kwargs: dict[str, Any] = {
                    "savepath": savepath,
                    "relative_dir_paths": None,
                    "source": f"strm_sync.{sync_mode}",
                    "recursive_savepath": True,
                    "allow_static_path_rescan": allow_static_here,
                    "include_static_base": False,
                    "wait_if_busy": True,
                    "max_wait_seconds": 60.0,
                    "trigger_strm": False,
                    "progress_hook": _on_acc_progress,
                    "request_interval_sec": request_interval_sec,
                    "cancel_event": cancel_event,
                }
                if force_empty_overwrite:
                    refresh_kwargs["force_empty_overwrite"] = True
                st = refresh_drive_account_lsdir_paths(acc_id, **refresh_kwargs)
                res_local["scanned_dirs"] += int(getattr(st, "scanned_dirs", 0) or 0)
                res_local["scanned_files"] += int(getattr(st, "cached_items", 0) or 0)
                res_local["pending_dirs"] += int(getattr(st, "pending_dirs", 0) or 0)
                if bool(getattr(st, "paused", False)):
                    res_local["paused"] = True
                    res_local["incomplete"] = True
                    break
                fd = int(getattr(st, "failed_dirs", 0) or 0)
                rec_fd = int(getattr(st, "recovered_failed_dirs", 0) or 0)
                cliff_cnt = int(getattr(st, "cliff_frozen_dirs", 0) or 0)
                if rec_fd > 0:
                    res_local["recovered_failed_dirs"] += rec_fd
                cliff_paths_set: set[str] = set()
                if cliff_cnt > 0:
                    res_local["cliff_frozen_dirs"] += cliff_cnt
                    for cp_path in list(getattr(st, "cliff_frozen_paths", ()) or ()):
                        if cp_path:
                            cliff_paths_set.add(str(cp_path))
                            if cp_path not in res_local["cliff_frozen_paths"]:
                                res_local["cliff_frozen_paths"].append(str(cp_path))
                    res_local["errors"].append(
                        f"{acc_name}({savepath}): 触发归零断崖保护（{cliff_cnt} 个原非空目录突变为 0 项，已冻结清空并禁删孤儿）"
                    )
                # F-M08: 严格拆分「真实回炉失败目录数（fd - cliff_cnt）」与「归零断崖冻结目录数」，避免重复/错位播报
                real_fd = max(0, fd - cliff_cnt)
                if real_fd > 0:
                    res_local["failed_dirs"] += real_fd
                    for fp_miss in list(getattr(st, "failed_dir_paths", ()) or ()):
                        if fp_miss and str(fp_miss) not in cliff_paths_set and fp_miss not in res_local["failed_dir_paths"]:
                            res_local["failed_dir_paths"].append(str(fp_miss))
                    res_local["errors"].append(f"{acc_name}({savepath}): {real_fd} 个子目录经 2 轮回炉仍失败，已保留精准断点")
                covered.update(getattr(st, "covered_roots", ()))
                if not scan_is_complete(st):
                    res_local["incomplete"] = True
                res_local["refreshed"] = True
            except DriveAccountLsdirScanBusyError as busy_exc:
                res_local["busy"] = res_local.get("busy", 0) + 1
                res_local["incomplete"] = True
                res_local["errors"].append(
                    f"{acc_name}({savepath}): 该账号正在后台扫盘中（等待锁超时，本次仅读取已落库部分缓存），"
                    f"请待首扫完成后重新全量同步（{busy_exc}）"
                )
            except Exception as exc:
                res_local["incomplete"] = True
                res_local["errors"].append(f"{acc_name}({savepath}): {exc}")

        if (sync_mode == "full" and not res_local["incomplete"] and not res_local["errors"]
                and not res_local["paused"] and not (cancel_event and cancel_event.is_set())):
            complete_strm_full_scan(acc_id, acc_dtype, dynamic_roots, static_root, covered, previous)
        if not scan_is_complete(account_id=acc_id, drive_type=acc_dtype):
            res_local["incomplete"] = True
        with progress_lock:
            accounts_done_count += 1
        return res_local

    def _merge_local(snap_ref: dict[str, Any], local: dict[str, Any]) -> None:
        out.scanned_dirs += local["scanned_dirs"]
        out.scanned_files += local["scanned_files"]
        out.pending_dirs_total += local["pending_dirs"]
        out.refresh_failed_dirs += local["failed_dirs"]
        out.refresh_recovered_failed_dirs += local["recovered_failed_dirs"]
        out.cliff_frozen_dirs += local["cliff_frozen_dirs"]
        for fp_miss in local["failed_dir_paths"]:
            if fp_miss not in out.refresh_failed_dir_paths and len(out.refresh_failed_dir_paths) < 50:
                out.refresh_failed_dir_paths.append(fp_miss)
        for cp_path in local["cliff_frozen_paths"]:
            if cp_path not in out.cliff_frozen_paths and len(out.cliff_frozen_paths) < 50:
                out.cliff_frozen_paths.append(cp_path)
        out.busy_errors += local.get("busy", 0)
        out.refresh_errors.extend(local["errors"])
        if local["incomplete"]:
            out.scan_incomplete = True
        if local["refreshed"]:
            out.cache_refreshed = True
        if local["paused"]:
            out.paused_by_user = True
        if local["skipped_static"]:
            out.skipped_static_accounts.append(str(snap_ref["name"]))

    if eff_concurrency > 1 and len(acc_snapshots) > 1:
        with ThreadPoolExecutor(max_workers=min(eff_concurrency, len(acc_snapshots)), thread_name_prefix="strm-scan") as pool:
            futs = {pool.submit(_refresh_one_account, snap): snap for snap in acc_snapshots}
            for fut in as_completed(futs):
                _merge_local(futs[fut], fut.result())
    else:
        for snap in acc_snapshots:
            local = _refresh_one_account(snap)
            _merge_local(snap, local)
            if local["paused"]:
                break

    db.expire_all()

    if out.paused_by_user or (cancel_event is not None and cancel_event.is_set()):
        duration_ms = int((time.monotonic() - started_mono) * 1000)
        pause_msg = (
            f"已安全暂停并保存扫盘断点（已扫 {out.scanned_dirs} 目录，待续扫 {out.pending_dirs_total} 目录，已缓存 {out.scanned_files} 项），"
            "未删除任何现有 .strm；下次点击「从断点继续」将接着扫描。"
        )
        emit_progress(
            {
                "stage": "paused",
                "paused": True,
                "scanned_dirs": out.scanned_dirs,
                "pending_dirs": out.pending_dirs_total,
                "cached_items": out.scanned_files,
                "message": pause_msg,
            }
        )
        out.early_return = {
            "ok": True,
            "paused": True,
            "mode": sync_mode,
            "dry_run": bool(dry_run),
            "root_dir": root_dir,
            "scanned_dirs": out.scanned_dirs,
            "scanned_files": out.scanned_files,
            "pending_dirs": out.pending_dirs_total,
            "candidates": 0,
            "added": 0,
            "updated": 0,
            "unchanged": 0,
            "pruned": 0,
            "duration_ms": duration_ms,
            "cache_refreshed": out.cache_refreshed,
            "message": pause_msg,
        }
        return out

    if out.refresh_errors and out.scanned_dirs == 0 and not out.skipped_static_accounts and out.cliff_frozen_dirs == 0:
        err_text = "；".join(out.refresh_errors[:3])
        duration_ms = int((time.monotonic() - started_mono) * 1000)
        fail_payload = {
            "ok": False,
            "mode": sync_mode,
            "dry_run": bool(dry_run),
            "reason": "cache_refresh_failed", "prune_orphans": False,
            "prune_downgraded_reason": "partial_refresh_incomplete", "failed_dirs": out.refresh_failed_dirs,
            "scanned_dirs": 0,
            "scanned_files": 0,
            "candidates": 0,
            "added": 0,
            "updated": 0,
            "unchanged": 0,
            "pruned": 0,
            "skipped": [{"path": "", "reason": err_text}],
            "duration_ms": duration_ms,
            "cache_refreshed": False,
            "message": f"STRM {sync_mode} 同步失败（前置缓存刷新异常）：{err_text}",
        }
        fac._upsert_strm_sync_state(
            db,
            account_id=0,
            root_dir=root_dir,
            mode=sync_mode,
            ok=False,
            result_payload=fail_payload,
            error=err_text,
        )
        try:
            from app.services import operation_logs

            operation_logs.write_operation_log(
                db,
                module="strm_sync",
                action=sync_mode,
                status="failed",
                trigger=trigger,
                target_type="strm",
                target_name=root_dir,
                summary=fail_payload["message"],
                error_message=err_text,
                duration_ms=duration_ms,
            )
        except Exception as exc:
            logger.debug("写入 STRM 同步失败操作日志异常 err=%s", exc)
        out.early_return = fail_payload
        return out

    if not scan_is_complete(refresh_errors=out.refresh_errors) or out.refresh_failed_dirs > 0 or out.cliff_frozen_dirs > 0:
        out.scan_incomplete = True
    return out


def stage3_prepare_prune_and_entries(
    db: Session,
    *,
    config: dict[str, Any],
    accounts: list[Any],
    all_configured_accounts: list[Any],
    account_ids: list[int] | None,
    prefix_url: str,
    sync_mode: str,
    include_staging: bool,
    refresh_first: bool,
    effective_prune: bool,
    refresh_out: RefreshStageOutcome,
    root_dir: str,
) -> StreamPrepOutcome:
    """阶段 3：核验删孤儿安全降级条件、计算子集保护谓词并构造流式/传统候选条目流。"""
    fac = _facade()
    from app.services.dl302_strm_parts.streaming_writer import (
        collect_strm_safe_keys,
        estimate_strm_candidate_count,
        iter_strm_entries,
    )
    from app.services.drive_account_lsdir_scan import scan_is_complete
    prune_downgraded_reason: str | None = None
    if not refresh_first and any(not scan_is_complete(account_id=a.id, drive_type=a.drive_type) for a in accounts):
        refresh_out.scan_incomplete = True
    if effective_prune:
        if not refresh_first and sync_mode == "full":
            effective_prune = False
            prune_downgraded_reason = "stale_cache_without_refresh"
            logger.warning("STRM full sync 未执行前置刷新（refresh_first=False），强制关闭 prune_orphans 保护存量 STRM")
        elif refresh_out.cliff_frozen_dirs > 0:
            effective_prune = False
            prune_downgraded_reason = "cliff_drop_frozen"
            logger.warning(
                "STRM full sync 触发非空目录归零断崖保护（frozen_dirs=%d），强制关闭 prune_orphans 保护存量 STRM",
                refresh_out.cliff_frozen_dirs,
            )
        elif refresh_out.scan_incomplete or any(
            not scan_is_complete(account_id=int(acc.id), drive_type=str(acc.drive_type or ""))
            for acc in accounts
        ):
            effective_prune = False
            prune_downgraded_reason = "partial_refresh_incomplete"
            logger.warning(
                "STRM full sync 检测到前置扫盘未完全成功（errors=%d, failed_dirs=%d），强制关闭 prune_orphans 保护存量 STRM",
                len(refresh_out.refresh_errors),
                refresh_out.refresh_failed_dirs,
            )
    since_dt: datetime | None = None
    if sync_mode == "incremental":
        state_row = (
            db.execute(
                select(StrmSyncState).where(
                    StrmSyncState.account_id == 0,
                    StrmSyncState.root_dir == str(root_dir)[:255],
                )
            )
            .scalars()
            .first()
        )
        if state_row is not None and state_row.last_incremental_at is not None:
            since_dt = state_row.last_incremental_at
    effective_mode = "independent" if str(config.get("strm_mode") or "auto") == "independent" else "auto"
    sync_tree_stats: dict[str, Any] = {}
    use_streaming = (
        (effective_mode == "independent" and fac.build_independent_strm_tree is fac._ORIG_BUILD_INDEPENDENT_STRM_TREE)
        or (effective_mode == "auto" and fac.build_auto_strm_tree is fac._ORIG_BUILD_AUTO_STRM_TREE)
    )
    sync_stream_entries: Iterable[tuple[str, str]] | None = None
    sync_legacy_tree: dict[str, str] | None = None
    selected_id_set = {int(a.id) for a in accounts}
    all_id_set = {int(a.id) for a in all_configured_accounts}
    is_account_subset = bool(account_ids) and (selected_id_set != all_id_set)
    protected_keys: set[str] | None = None
    prune_predicate = None
    if is_account_subset:
        other_accounts = [a for a in all_configured_accounts if int(a.id) not in selected_id_set]
        protected_keys = collect_strm_safe_keys(
            db,
            other_accounts,
            config,
            mode=effective_mode,
            include_staging=bool(include_staging),
        )
        if effective_prune:
            layout = str(config.get("strm_layout") or "account").strip().lower()
            dl2_drives = config.get("dl2_strm_drives")
            if effective_mode != "independent":
                effective_prune = False
                prune_downgraded_reason = "account_subset_auto_mode"
                logger.warning("STRM full sync 按账号子集过滤且处于 auto 模式，无法按账号区分孤儿，已关闭 prune_orphans 保护存量 STRM")
            elif layout == "account":
                allowed_dirs = {
                    fac.truncate_component_utf8(fac._sanitize_path_segment(str(a.name or "").strip() or f"account-{a.id}"))
                    for a in accounts
                }

                def _account_dir_predicate(rel_path: str, _target: Path, _dirs: set[str] = allowed_dirs) -> bool:
                    top = str(rel_path or "").split("/", 1)[0]
                    return bool(top and top in _dirs)

                prune_predicate = _account_dir_predicate
            else:
                selected_routes = {
                    r
                    for a in accounts
                    for r in (fac._drive_route_for(str(a.drive_type or ""), dl2_drives=dl2_drives),)
                    if r
                }
                other_routes = {
                    r
                    for a in other_accounts
                    for r in (fac._drive_route_for(str(a.drive_type or ""), dl2_drives=dl2_drives),)
                    if r
                }
                exclusive_routes = selected_routes - other_routes
                if not exclusive_routes:
                    effective_prune = False
                    prune_downgraded_reason = "account_subset_shared_drive_flat"
                    logger.warning(
                        "STRM full sync 按账号子集过滤且同类型网盘存在未选中账号（flat 布局无法区分归属），已关闭 prune_orphans 保护存量 STRM"
                    )
                else:
                    route_markers = tuple(f"{r.rstrip('/')}/" for r in exclusive_routes)

                    def _flat_route_predicate(_rel_path: str, target: Path, _markers: tuple[str, ...] = route_markers) -> bool:
                        content = fac._read_managed_file(target)
                        if not content:
                            return False
                        parsed_path = urlparse(content.strip()).path
                        return any(parsed_path.startswith(m) for m in _markers)

                    prune_predicate = _flat_route_predicate

    pre_unsafe_prune_reasons: list[str] = []
    if effective_prune and sync_mode == "full":
        cookie_missing_list = fac.list_strm_cookie_missing_accounts(db)
        if cookie_missing_list:
            pre_unsafe_prune_reasons.append(f"缺网页 Cookie 账号({len(cookie_missing_list)})")
        inactive_enabled = [
            str(getattr(a, "name", "") or f"#{getattr(a, 'id', 0)}")
            for a in db.execute(select(DriveAccount).where(DriveAccount.enabled.is_(True), DriveAccount.drive_type.in_(fac._strm_active_drive_types(db)))).scalars().all()
            if str(getattr(a, "runtime_status", "") or "").lower() != "active"
            and fac.account_supports_strm_302(a)[0]
            and fac.list_account_strm_sources(config, a, include_staging=bool(include_staging))
        ]
        if inactive_enabled:
            pre_unsafe_prune_reasons.append(f"失活/异常账号({','.join(inactive_enabled[:5])})")

    if use_streaming:
        estimated_candidates = estimate_strm_candidate_count(db, accounts, since=since_dt)
        sync_stream_entries = iter_strm_entries(
            db,
            accounts,
            prefix_url,
            config,
            mode=effective_mode,
            since=since_dt,
            include_staging=bool(include_staging),
            stats_out=sync_tree_stats, with_owner=True, with_source_path=True, partial=is_account_subset,
        )
    else:
        if effective_mode == "independent":
            sync_legacy_tree, _, _ = fac.build_independent_strm_tree(
                db,
                accounts,
                prefix_url,
                config,
                since=since_dt,
                include_staging=bool(include_staging),
                stats_out=sync_tree_stats,
            )
        else:
            sync_legacy_tree, _ = fac.build_auto_strm_tree(
                db,
                accounts,
                prefix_url,
                config,
                since=since_dt,
                include_staging=bool(include_staging),
                stats_out=sync_tree_stats,
            )
        estimated_candidates = len(sync_legacy_tree)

    return StreamPrepOutcome(
        effective_mode=effective_mode,
        effective_prune=effective_prune,
        prune_downgraded_reason=prune_downgraded_reason,
        protected_keys=protected_keys,
        prune_predicate=prune_predicate,
        pre_unsafe_prune_reasons=pre_unsafe_prune_reasons,
        use_streaming=use_streaming,
        sync_stream_entries=sync_stream_entries,
        sync_legacy_tree=sync_legacy_tree,
        sync_tree_stats=sync_tree_stats,
        estimated_candidates=estimated_candidates,
        since_dt=since_dt,
    )


def stage4_write_strm_files(
    db: Session,
    *,
    root_dir: str,
    prefix_url: str,
    sync_mode: str,
    dry_run: bool,
    label: str,
    refresh_out: RefreshStageOutcome,
    prep: StreamPrepOutcome,
    started_mono: float,
    hb: Any,
    emit_progress: Callable[[dict[str, Any]], None],
    cancel_event: threading.Event | None,
) -> tuple[dict[str, Any], dict[str, Any] | None, int, bool, str | None]:
    """阶段 4：获取 write_gate 流式并发落盘本地 .strm 并处理写盘阶段安全暂停。"""
    fac = _facade()
    from app.services.dl302_strm_parts.streaming_writer import resolve_strm_write_workers
    from app.services.write_gate import write_gate

    effective_prune = prep.effective_prune
    prune_downgraded_reason = prep.prune_downgraded_reason
    write_workers_cfg = resolve_strm_write_workers()
    write_started_mono = time.monotonic()
    hb.beat("write_files", progress=f"预估 {prep.estimated_candidates} 文件（{write_workers_cfg} 线程流式落盘）")
    emit_progress(
        {
            "stage": "write_files",
            "write_done": 0,
            "write_total": prep.estimated_candidates,
            "percent": 86,
            "eta_seconds": max(1, int(round(prep.estimated_candidates / 3500.0))) if prep.estimated_candidates > 0 else 1,
            "eta_basis": "write_est",
            "message": f"正在流式并发写入本地 .strm 文件（{write_workers_cfg} 线程 · 预估 {prep.estimated_candidates} 个候选）...",
        }
    )

    def _on_write_progress(done_cnt: int, tot_cnt: int, rel_file: str) -> None:
        pct = 86 + int(round((done_cnt / max(1, tot_cnt)) * 13))
        elapsed_w = max(0.05, time.monotonic() - write_started_mono)
        rate = done_cnt / elapsed_w
        rem_files = max(0, tot_cnt - done_cnt)
        write_eta = 0 if rem_files == 0 else max(1, int(round(rem_files / max(1.0, rate))))
        emit_progress(
            {
                "stage": "write_files",
                "write_done": done_cnt,
                "write_total": tot_cnt,
                "current_path": rel_file,
                "percent": min(99, pct),
                "eta_seconds": write_eta,
                "eta_basis": "write_rate",
                "message": f"正在流式并发写入 .strm（{write_workers_cfg} 线程）：{done_cnt}/{tot_cnt} · {int(round(rate))}/s",
            }
        )

    def _resolve_sync_prune_safety() -> tuple[bool, Any]:
        nonlocal effective_prune, prune_downgraded_reason
        # 未迁移的 JSON 清单也会在尾批写入后调用此回调。
        if cancel_event is not None and cancel_event.is_set():
            effective_prune = False
        if not effective_prune or sync_mode != "full":
            return effective_prune, prep.prune_predicate
        reasons = list(prep.pre_unsafe_prune_reasons)
        if fac._inspect_reconcile_unsafe_accounts(db, fac.load_effective_strm_config(db, create_if_missing=False)):
            reasons.append("扫描未完成、协议漂移或存在未刷目录")
        empty_cache_list = list(prep.sync_tree_stats.get("empty_cache_accounts") or [])
        if empty_cache_list:
            empty_names_str = ",".join(str(it.get("name") or "") for it in empty_cache_list[:5])
            reasons.append(f"空缓存账号({empty_names_str})")
        if reasons:
            effective_prune = False
            prune_downgraded_reason = "unsafe_or_empty_accounts"
            logger.warning(
                "STRM full sync 检测到异常/空缓存账号（%s），强制关闭 prune_orphans 保护存量 STRM",
                "；".join(reasons),
            )
        return effective_prune, prep.prune_predicate

    with write_gate(
        db,
        task=f"STRM {label}",
        module="strm_sync",
        action=sync_mode,
        register_heartbeat=False,
        use_heavy_slot=False,
    ):
        stats = fac._write_strm_files(
            root_dir=root_dir,
            mode=prep.effective_mode,
            tree=prep.sync_legacy_tree,
            entries=prep.sync_stream_entries,
            prune_orphans=effective_prune,
            merge_manifest=(sync_mode == "incremental"),
            dry_run=bool(dry_run),
            protected_keys=prep.protected_keys,
            prune_predicate=prep.prune_predicate,
            prefix_url=prefix_url,
            progress_cb=_on_write_progress,
            heartbeat_cb=lambda done: hb.beat("write_files", progress=f"已写入 {done} 文件"),
            post_stream_safety_cb=_resolve_sync_prune_safety,
            cancel_event=cancel_event,
            total_hint=prep.estimated_candidates,
            max_workers=write_workers_cfg,
            streaming_mode=prep.use_streaming,
        )

    candidate_total = int(stats.get("candidates") or 0)
    if stats.get("cancelled") or (cancel_event is not None and cancel_event.is_set()):
        duration_ms = int((time.monotonic() - started_mono) * 1000)
        pruned = int(stats.get("removed_files") or 0) if not dry_run else 0
        pause_write_msg = (
            f"STRM {label}在写盘阶段已安全暂停：已处理 {candidate_total} 项"
            f"（新增 {stats['added_files']}、更新 {stats['updated_files']}、未变 {stats['unchanged_files']}），"
            f"暂停前已清理 {pruned} 个孤儿，已保留剩余清单，下次运行将直接跳过已落盘文件"
        )
        emit_progress(
            {
                "stage": "paused",
                "paused": True,
                "write_done": candidate_total,
                "write_total": max(candidate_total, prep.estimated_candidates),
                "message": pause_write_msg,
            }
        )
        early_paused = {
            "ok": True,
            "paused": True,
            "cancelled": True,
            "mode": sync_mode,
            "strm_mode": prep.effective_mode,
            "dry_run": bool(dry_run),
            "root_dir": root_dir,
            "scanned_dirs": refresh_out.scanned_dirs,
            "scanned_files": refresh_out.scanned_files,
            "candidates": candidate_total,
            "added": int(stats["added_files"]),
            "updated": int(stats["updated_files"]),
            "unchanged": int(stats["unchanged_files"]),
            "pruned": pruned,
            "total_files": int(stats["generated_files"]),
            "write_workers": int(stats.get("write_workers") or write_workers_cfg),
            "write_duration_ms": int(stats.get("write_duration_ms") or 0),
            "write_rate_per_sec": float(stats.get("write_rate_per_sec") or 0.0),
            "streaming_mode": bool(stats.get("streaming_mode", prep.use_streaming)),
            "duration_ms": duration_ms,
            "cache_refreshed": refresh_out.cache_refreshed,
            "message": pause_write_msg,
        }
        return stats, early_paused, write_workers_cfg, effective_prune, prune_downgraded_reason

    writer_prune_downgraded = stats.get("prune_downgraded_reason")
    if writer_prune_downgraded and not prune_downgraded_reason:
        effective_prune = False
        prune_downgraded_reason = str(writer_prune_downgraded)
    return stats, None, write_workers_cfg, effective_prune, prune_downgraded_reason


def _sync_success(refresh, stats, reason):
    if refresh.refresh_failed_dirs or refresh.cliff_frozen_dirs or stats.get("skipped_os_errors"):
        return False
    if refresh.busy_errors and refresh.busy_errors == len(refresh.refresh_errors) and refresh.cache_refreshed:
        return reason == "partial_refresh_incomplete"
    return not (refresh.scan_incomplete or refresh.refresh_errors or reason in {"partial_refresh_incomplete", "output_cliff"})


def stage5_finalize_sync_result(
    db: Session,
    *,
    config: dict[str, Any],
    accounts: list[Any],
    account_ids: list[int] | None,
    root_dir: str,
    sync_mode: str,
    dry_run: bool,
    trigger: str,
    label: str,
    started_mono: float,
    refresh_out: RefreshStageOutcome,
    prep: StreamPrepOutcome,
    skipped_unconfigured_accounts: list[str],
    stats: dict[str, Any],
    write_workers_cfg: int,
    effective_prune: bool,
    prune_downgraded_reason: str | None,
) -> dict[str, Any]:
    """阶段 5：汇总完整性核验、拼接告警摘要、更新水位、派发 302 预热/伴随钩子并落操作日志。"""
    fac = _facade()
    candidate_total = int(stats.get("candidates") or 0)
    duration_ms = int((time.monotonic() - started_mono) * 1000)

    if prune_downgraded_reason == "stale_cache_without_refresh":
        orphan_note = f"，本次未刷新缓存已保护禁删（保留 {stats['skipped_orphans']} 个旧 .strm）"
    elif prune_downgraded_reason == "cliff_drop_frozen":
        orphan_note = f"，触发非空目录归零断崖保护已强制禁删（保留 {stats['skipped_orphans']} 个旧 .strm）"
    elif prune_downgraded_reason in {"account_subset_auto_mode", "account_subset_shared_drive_flat"}:
        orphan_note = f"，按账号过滤模式已保护其他账号不删（保留 {stats['skipped_orphans']} 个旧 .strm，如需全盘清理请不传 account_ids）"
    elif prune_downgraded_reason in {"first_sync_no_manifest", "empty_output_no_previous_manifest"}:
        orphan_note = "，首次生成尚未建立本地清单，已保护禁删以防误清外部目录"
    elif prune_downgraded_reason == "unsafe_or_empty_accounts":
        orphan_note = f"，存在异常或空缓存账号已保护禁删（保留 {stats['skipped_orphans']} 个旧 .strm）"
    elif prune_downgraded_reason:
        orphan_note = f"，前置扫盘未完全成功已保护禁删（保留 {stats['skipped_orphans']} 个旧 .strm）"
    elif sync_mode == "full" and not effective_prune and stats.get("skipped_orphans", 0) > 0:
        orphan_note = f"，已跳过 {stats['skipped_orphans']} 个源端不存在的旧 .strm（未删除）"
    elif stats.get("removed_files", 0) > 0:
        orphan_note = f"，清理孤儿 {stats['removed_files']} 个"
    else:
        orphan_note = ""

    sync_account_breakdown = list(prep.sync_tree_stats.get("account_breakdown") or [])
    sync_empty_cache_accounts = list(prep.sync_tree_stats.get("empty_cache_accounts") or [])
    sync_skipped_unmanaged_cas = int(prep.sync_tree_stats.get("skipped_unmanaged_cas_count") or 0)
    sync_skipped_unmanaged_external = int(stats.get("skipped_unmanaged_external") or 0)
    warn_notes: list[str] = []
    if sync_empty_cache_accounts:
        empty_names = "、".join(item["name"] for item in sync_empty_cache_accounts if item.get("name"))
        warn_notes.append(f"警告：{empty_names} 目录缓存为 0 未参与本次同步")
        logger.warning("STRM %s 检测到空缓存账号 accounts=%s", sync_mode, [item["name"] for item in sync_empty_cache_accounts])
    if sync_skipped_unmanaged_cas > 0:
        warn_notes.append(f"已跳过 {sync_skipped_unmanaged_cas} 个未转换旧版 .cas（避免 404）")
    if sync_skipped_unmanaged_external > 0:
        warn_notes.append(f"已保护跳过 {sync_skipped_unmanaged_external} 个外部未纳管 .strm（非本系统 /dl2/ 归属）")
    if refresh_out.skipped_static_accounts:
        warn_notes.append(f"静态归档库直接复用已有缓存（未重扫）：{'、'.join(refresh_out.skipped_static_accounts)}")
    if skipped_unconfigured_accounts:
        warn_notes.append(f"已跳过 {len(skipped_unconfigured_accounts)} 个未配默认目录的播放号")
    if refresh_out.cliff_frozen_dirs > 0:
        warn_notes.append(
            f"警告：检测到 {refresh_out.cliff_frozen_dirs} 个原非空目录突变为 0 项，已触发归零断崖保护（冻结清空并禁删孤儿）"
        )
    if refresh_out.refresh_failed_dirs > 0:
        warn_notes.append(
            f"检测到 {refresh_out.refresh_failed_dirs} 个遗漏目录（已保留精准断点并禁删孤儿，可一键仅补扫遗漏目录）"
        )
    elif refresh_out.refresh_recovered_failed_dirs > 0:
        warn_notes.append(f"已自动回炉补扫恢复 {refresh_out.refresh_recovered_failed_dirs} 个瞬时失败目录（0 遗漏）")
    non_failed_dir_errors = [
        str(err)
        for err in refresh_out.refresh_errors
        if "经 2 轮回炉仍失败" not in str(err) and "触发归零断崖保护" not in str(err)
    ]
    if non_failed_dir_errors:
        err_preview = "；".join(non_failed_dir_errors[:2])
        if len(non_failed_dir_errors) > 2:
            err_preview += f" 等 {len(non_failed_dir_errors)} 项"
        warn_notes.append(
            f"警告：部分账号缓存刷新未完成或仍在后台扫盘（{err_preview}），"
            "本次仅按现有缓存生成并已保护禁删孤儿，待后台扫盘完成后请重新全量同步"
        )
    sync_skipped_os_errors = int(stats.get("skipped_os_errors") or 0)
    if sync_skipped_os_errors > 0:
        warn_notes.append(f"警告：{sync_skipped_os_errors} 个 .strm 写入或删除失败，请检查磁盘空间或权限后重试")

    integrity = fac._build_sync_integrity_report(
        dry_run=bool(dry_run),
        candidate_total=candidate_total,
        generated_files=int(stats["generated_files"]),
        refresh_errors=refresh_out.refresh_errors,
        refresh_failed_dirs=refresh_out.refresh_failed_dirs,
        refresh_failed_dir_paths=refresh_out.refresh_failed_dir_paths,
        refresh_recovered_failed_dirs=refresh_out.refresh_recovered_failed_dirs,
        empty_cache_accounts=sync_empty_cache_accounts,
        skipped_os_errors=sync_skipped_os_errors,
        cliff_frozen_dirs=refresh_out.cliff_frozen_dirs,
        cliff_frozen_paths=refresh_out.cliff_frozen_paths,
    )
    warn_suffix = ("；" + "；".join(warn_notes)) if warn_notes else ""
    msg = (
        f"{'[预览] ' if dry_run else ''}STRM {label}完成：候选 {candidate_total}，新增 {stats['added_files']}，"
        f"更新 {stats['updated_files']}，未变 {stats['unchanged_files']}，总计 {stats['generated_files']}{orphan_note}{warn_suffix}"
    )
    result = {
        "ok": _sync_success(refresh_out, stats, prune_downgraded_reason),
        "mode": sync_mode,
        "strm_mode": prep.effective_mode,
        "dry_run": bool(dry_run),
        "prune_orphans": effective_prune,
        "prune_downgraded_reason": prune_downgraded_reason,
        "root_dir": root_dir,
        "scanned_dirs": refresh_out.scanned_dirs,
        "scanned_files": refresh_out.scanned_files,
        "candidates": candidate_total,
        "added": int(stats["added_files"]),
        "updated": int(stats["updated_files"]),
        "unchanged": int(stats["unchanged_files"]),
        "pruned": int(stats["removed_files"]),
        "delete_failed": int(stats.get("delete_failed", 0)),
        "skipped_os_errors": sync_skipped_os_errors,
        "pruned_sidecars": int(stats.get("removed_sidecars", 0)),
        "skipped_orphans": int(stats.get("skipped_orphans", 0)),
        "skipped_unmanaged_external": sync_skipped_unmanaged_external,
        "pruned_paths": stats.get("pruned_paths", []),
        "total_files": int(stats["generated_files"]),
        "failed_dirs": refresh_out.refresh_failed_dirs,
        "failed_dir_paths": refresh_out.refresh_failed_dir_paths[:50],
        "recovered_failed_dirs": refresh_out.refresh_recovered_failed_dirs,
        "cliff_frozen_dirs": refresh_out.cliff_frozen_dirs,
        "cliff_frozen_paths": refresh_out.cliff_frozen_paths[:50],
        "integrity": integrity,
        "skipped": [{"path": "", "reason": err} for err in refresh_out.refresh_errors],
        "skipped_static_accounts": refresh_out.skipped_static_accounts,
        "skipped_unconfigured_accounts": skipped_unconfigured_accounts,
        "account_breakdown": sync_account_breakdown,
        "empty_cache_accounts": sync_empty_cache_accounts,
        "skipped_unmanaged_cas_count": sync_skipped_unmanaged_cas,
        "write_workers": int(stats.get("write_workers") or write_workers_cfg),
        "write_duration_ms": int(stats.get("write_duration_ms") or 0),
        "write_rate_per_sec": float(stats.get("write_rate_per_sec") or 0.0),
        "streaming_mode": bool(stats.get("streaming_mode", prep.use_streaming)),
        "duration_ms": duration_ms,
        "cache_refreshed": refresh_out.cache_refreshed,
        "message": msg,
    }
    if not dry_run:
        sync_state_ok = result["ok"] and bool(integrity.get("complete", True))
        fac._upsert_strm_sync_state(
            db, account_id=0, root_dir=root_dir, mode=sync_mode,
            ok=sync_state_ok and not (account_ids and prep.sync_tree_stats.get("scan_started_at")),
            scan_started_at=prep.sync_tree_stats.get("scan_started_at"),
            result_payload=result,
        )
        for acc in accounts:
            fac._upsert_strm_sync_state(
                db, account_id=int(acc.id), root_dir=root_dir, mode=sync_mode,
                ok=sync_state_ok, scan_started_at=prep.sync_tree_stats.get("scan_started_at"),
                result_payload={
                    "mode": sync_mode,
                    "added": result["added"],
                    "updated": result["updated"],
                    "total_files": result["total_files"],
                },
            )
        try:
            from app.services import core_client

            changed_urls = list(stats.get("changed_urls") or [])
            changed_set = set(changed_urls)
            all_urls = list(stats.get("all_urls") or [])
            prewarm_urls = changed_urls + [u for u in all_urls if u not in changed_set]
            if prewarm_urls:
                core_client.submit_prewarm(prewarm_urls, sync=False, trigger=f"sync:{sync_mode}")
        except Exception as prewarm_exc:
            logger.debug("dl2 预热触发跳过 sync mode=%s err=%s", sync_mode, prewarm_exc)
        single_sync_acc_id = int(accounts[0].id) if (account_ids and len(accounts) == 1) else None
        post_hooks = fac._dispatch_strm_phase3_post_hooks(
            config=config,
            root_dir=root_dir,
            stats=stats, sync_safe=bool(result["ok"] and effective_prune and not prune_downgraded_reason),
            trigger=f"sync:{sync_mode}",
            account_id=single_sync_acc_id,
            sidecar_full_library=False,
            debounce_seconds=1.0,
        )
        result["sidecar_mirror_triggered"] = bool(post_hooks.get("sidecar_mirror_triggered"))
    try:
        from app.services import operation_logs

        operation_logs.write_operation_log(
            db,
            module="strm_sync",
            action=sync_mode,
            status="success" if result["ok"] else "partial",
            trigger=trigger,
            target_type="strm",
            target_name=root_dir,
            summary=msg,
            detail={
                "mode": sync_mode,
                "dry_run": bool(dry_run),
                "prune_orphans": effective_prune,
                "candidates": candidate_total,
                "added": result["added"],
                "updated": result["updated"],
                "unchanged": result["unchanged"],
                "pruned": result["pruned"],
                "total_files": result["total_files"],
                "cliff_frozen_dirs": result["cliff_frozen_dirs"],
                "write_workers": result["write_workers"],
                "write_duration_ms": result["write_duration_ms"],
                "write_rate_per_sec": result["write_rate_per_sec"],
                "streaming_mode": result["streaming_mode"],
            },
            duration_ms=duration_ms,
        )
    except Exception:
        logger.warning("写入 strm_sync 运行日志失败", exc_info=True)
    return result
