"""v2.58.0 (P3-1): 目录扫盘目标准备、断点恢复与收尾状态机（从 drive_account_lsdir_scan._refresh_account_paths 薄拆）。"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import logging
import threading
from typing import Any

from app.services.drive_account_lsdir_cache import (
    _normalize_parent_path,
    delete_drive_account_lsdir_cache_subtree_by_path,
    is_path_excluded,
)

logger = logging.getLogger(__name__)


def _scan_facade():
    from app.services import drive_account_lsdir_scan

    return drive_account_lsdir_scan


@dataclass
class ScanTargetPrep:
    queue: deque[tuple[str, Any]]
    visited_paths: dict[tuple[str, bool], None]
    static_targets: list[Any]
    lsdir_targets: list[Any]
    resumed_lsdir_base: str | None
    checkpoint_base_path: str | None
    checkpoint_signature: str | None
    fallback_tracked_recursive: bool


def _restore_checkpoint_into_queue(
    cp: dict[str, Any],
    *,
    queue: deque[tuple[str, Any]],
    visited_paths: dict[tuple[str, bool], None],
    stats: Any,
) -> bool:
    scan_mod = _scan_facade()
    restored_q = scan_mod._deserialize_queue_from_checkpoint(cp.get("pending_queue") or [])
    if not restored_q:
        return False
    queue.extend(restored_q)
    for item in cp.get("visited_keys") or []:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            visited_paths[(str(item[0]), bool(item[1]))] = None
    stats.resumed_from_checkpoint = True
    stats.visited_total = int(cp.get("visited_total") or len(visited_paths))
    if bool(cp.get("truncated")):
        stats.resume_partial = True
    return True


def prepare_scan_targets_and_checkpoints(
    *,
    account_id: int,
    drive_type: str,
    adapter: Any,
    adapter_cfg: Any,
    target_paths: list[Any],
    lsdir_scope: dict[str, Any],
    stats: Any,
    progress_hook: Any = None,
    cancel_event: threading.Event | None = None,
    force_empty_overwrite: bool = False,
) -> ScanTargetPrep:
    """初始化待扫队列、恢复未完成断点并分派 115 扁平 / 百度 listall 极速预扫。"""
    scan_mod = _scan_facade()
    TargetPathSpec = scan_mod.TargetPathSpec
    queue: deque[tuple[str, Any]] = deque()
    visited_paths: dict[tuple[str, bool], None] = {}
    static_targets: list[Any] = []
    lsdir_targets: list[Any] = []
    static_signature = lsdir_scope.get("static_signature")
    lsdir_signature = lsdir_scope.get("lsdir_signature")
    cache_base_path = scan_mod._normalize_optional_scan_path(lsdir_scope.get("cache_base_path"))
    resumed_lsdir_base: str | None = None

    for spec in target_paths:
        normalized_path = _normalize_parent_path(spec.full_path)
        if is_path_excluded(normalized_path, spec.excluded_subtrees):
            continue
        normalized_spec = TargetPathSpec(
            full_path=normalized_path,
            recursive=bool(spec.recursive),
            is_static=bool(spec.is_static),
            excluded_subtrees=tuple(spec.excluded_subtrees),
        )
        if normalized_spec.is_static:
            static_targets.append(normalized_spec)
            scan_mod.mark_static_scan_running(
                int(account_id),
                str(drive_type or ""),
                static_path=normalized_spec.full_path,
                signature=str(static_signature or "") or None,
            )
            if not cache_base_path and normalized_spec.recursive:
                cp = scan_mod.load_lsdir_scan_checkpoint(
                    int(account_id),
                    str(drive_type or ""),
                    base_path=normalized_spec.full_path,
                    signature=str(static_signature or "") or None,
                )
                scan_mod.mark_lsdir_scan_running(
                    int(account_id),
                    str(drive_type or ""),
                    base_path=normalized_spec.full_path,
                    signature=str(static_signature or "") or None,
                )
                if cp is not None and _restore_checkpoint_into_queue(
                    cp, queue=queue, visited_paths=visited_paths, stats=stats
                ):
                    resumed_lsdir_base = normalized_spec.full_path
                    logger.info(
                        "drive account static lsdir scan resumed from checkpoint account_id=%s drive_type=%s base_path=%s pending=%s visited=%s",
                        account_id,
                        drive_type,
                        normalized_spec.full_path,
                        len(queue),
                        len(visited_paths),
                    )
                    continue
        elif cache_base_path and normalized_spec.full_path == cache_base_path and normalized_spec.recursive:
            lsdir_targets.append(normalized_spec)
            cp = scan_mod.load_lsdir_scan_checkpoint(
                int(account_id),
                str(drive_type or ""),
                base_path=normalized_spec.full_path,
                signature=str(lsdir_signature or "") or None,
            )
            scan_mod.mark_lsdir_scan_running(
                int(account_id),
                str(drive_type or ""),
                base_path=normalized_spec.full_path,
                signature=str(lsdir_signature or "") or None,
            )
            if cp is not None and _restore_checkpoint_into_queue(
                cp, queue=queue, visited_paths=visited_paths, stats=stats
            ):
                resumed_lsdir_base = normalized_spec.full_path
                if stats.resume_partial:
                    logger.warning(
                        "drive account lsdir scan checkpoint truncated account_id=%s drive_type=%s missing_visited=%s",
                        account_id,
                        drive_type,
                        int(cp.get("missing_visited_count") or 0),
                    )
                logger.info(
                    "drive account lsdir scan resumed from checkpoint account_id=%s drive_type=%s base_path=%s pending=%s visited=%s partial=%s",
                    account_id,
                    drive_type,
                    normalized_spec.full_path,
                    len(queue),
                    len(visited_paths),
                    stats.resume_partial,
                )
                continue
        elif normalized_spec.recursive and not resumed_lsdir_base:
            custom_sig = str(lsdir_signature or static_signature or "") or None
            cp = scan_mod.load_lsdir_scan_checkpoint(
                int(account_id),
                str(drive_type or ""),
                base_path=normalized_spec.full_path,
                signature=custom_sig,
            )
            if cp is not None and _restore_checkpoint_into_queue(
                cp, queue=queue, visited_paths=visited_paths, stats=stats
            ):
                scan_mod.mark_lsdir_scan_running(
                    int(account_id),
                    str(drive_type or ""),
                    base_path=normalized_spec.full_path,
                    signature=custom_sig,
                )
                resumed_lsdir_base = normalized_spec.full_path
                logger.info(
                    "drive account custom recursive lsdir scan resumed from checkpoint account_id=%s drive_type=%s base_path=%s pending=%s visited=%s",
                    account_id,
                    drive_type,
                    normalized_spec.full_path,
                    len(queue),
                    len(visited_paths),
                )
                continue

        try:
            fid = scan_mod._resolve_dir_fid(adapter, normalized_path, raise_on_error=True)
        except TypeError:
            fid = scan_mod._resolve_dir_fid(adapter, normalized_path)
        except Exception as resolve_exc:
            # F-M06: 网络/接口异常绝不误判为目录已删除并删子树，仅记录失败保留旧缓存
            stats.failed_dirs += 1
            if normalized_spec.full_path not in stats.failed_dir_paths:
                stats.failed_dir_paths.append(normalized_spec.full_path)
            err_msg = f"resolve_dir_fid_error:{resolve_exc}"[:200]
            logger.warning(
                "lsdir scan _resolve_dir_fid transient error (preserving subtree cache) account_id=%s path=%s err=%s",
                account_id,
                normalized_path,
                resolve_exc,
            )
            if normalized_spec.is_static:
                scan_mod.mark_static_scan_failed(
                    int(account_id),
                    str(drive_type or ""),
                    static_path=normalized_spec.full_path,
                    signature=str(static_signature or "") or None,
                    error=err_msg,
                )
                if not cache_base_path and normalized_spec.recursive:
                    scan_mod.mark_lsdir_scan_failed(
                        int(account_id),
                        str(drive_type or ""),
                        base_path=normalized_spec.full_path,
                        signature=str(static_signature or "") or None,
                        error=err_msg,
                    )
            elif cache_base_path and normalized_spec.full_path == cache_base_path and normalized_spec.recursive:
                scan_mod.mark_lsdir_scan_failed(
                    int(account_id),
                    str(drive_type or ""),
                    base_path=normalized_spec.full_path,
                    signature=str(lsdir_signature or "") or None,
                    error=err_msg,
                )
            continue

        if not fid:
            def _delete_missing_subtree(_norm_path: str = normalized_path) -> None:
                with scan_mod.SessionLocal() as db:
                    try:
                        delete_drive_account_lsdir_cache_subtree_by_path(
                            db,
                            account_id=int(account_id),
                            full_path=_norm_path,
                        )
                        db.commit()
                    except Exception:
                        db.rollback()
                        raise

            scan_mod._with_lock_retry(_delete_missing_subtree)
            if normalized_spec.is_static:
                scan_mod.mark_static_scan_failed(
                    int(account_id),
                    str(drive_type or ""),
                    static_path=normalized_spec.full_path,
                    signature=str(static_signature or "") or None,
                    error="static_path_not_found",
                )
                if not cache_base_path and normalized_spec.recursive:
                    scan_mod.mark_lsdir_scan_failed(
                        int(account_id),
                        str(drive_type or ""),
                        base_path=normalized_spec.full_path,
                        signature=str(static_signature or "") or None,
                        error="static_path_not_found",
                    )
            elif cache_base_path and normalized_spec.full_path == cache_base_path and normalized_spec.recursive:
                scan_mod.mark_lsdir_scan_failed(
                    int(account_id),
                    str(drive_type or ""),
                    base_path=normalized_spec.full_path,
                    signature=str(lsdir_signature or "") or None,
                    error="cache_path_not_found",
                )
            continue

        if scan_mod._try_baidu_fast_listall_prefill(
            account_id=int(account_id),
            drive_type=str(drive_type or ""),
            adapter=adapter,
            adapter_cfg=adapter_cfg,
            spec=normalized_spec,
            stats=stats,
            queue=queue,
            cancel_event=cancel_event,
            progress_hook=progress_hook,
            force_empty_overwrite=bool(force_empty_overwrite),
        ):
            if stats.paused:
                break
            continue
        if scan_mod._try_115_fast_flat_prefill(
            account_id=int(account_id),
            drive_type=str(drive_type or ""),
            adapter=adapter,
            adapter_cfg=adapter_cfg,
            fid=str(fid),
            spec=normalized_spec,
            stats=stats,
            cancel_event=cancel_event,
            progress_hook=progress_hook,
            force_empty_overwrite=bool(force_empty_overwrite),
        ):
            if stats.paused:
                break
            continue
        queue.append((fid, normalized_spec))

    recursive_fallback_targets = [
        TargetPathSpec(
            full_path=_normalize_parent_path(sp.full_path),
            recursive=bool(sp.recursive),
            is_static=bool(sp.is_static),
            excluded_subtrees=tuple(sp.excluded_subtrees),
        )
        for sp in target_paths
        if bool(sp.recursive) and not is_path_excluded(_normalize_parent_path(sp.full_path), sp.excluded_subtrees)
    ]
    checkpoint_base_path = (
        cache_base_path
        if (lsdir_targets and cache_base_path)
        else (
            static_targets[0].full_path
            if (static_targets and static_targets[0].recursive)
            else (recursive_fallback_targets[0].full_path if recursive_fallback_targets else None)
        )
    )
    checkpoint_signature = (
        str(lsdir_signature or "") or None
        if (lsdir_targets and cache_base_path)
        else (
            str(static_signature or "") or None
            if (static_targets and static_targets[0].recursive)
            else (str(lsdir_signature or static_signature or "") or None)
        )
    )
    fallback_tracked_recursive = bool(
        not lsdir_targets
        and not (static_targets and static_targets[0].recursive)
        and checkpoint_base_path
    )
    if fallback_tracked_recursive and checkpoint_base_path and not stats.paused:
        scan_mod.mark_lsdir_scan_running(
            int(account_id),
            str(drive_type or ""),
            base_path=checkpoint_base_path,
            signature=checkpoint_signature,
        )

    return ScanTargetPrep(
        queue=queue,
        visited_paths=visited_paths,
        static_targets=static_targets,
        lsdir_targets=lsdir_targets,
        resumed_lsdir_base=resumed_lsdir_base,
        checkpoint_base_path=checkpoint_base_path,
        checkpoint_signature=checkpoint_signature,
        fallback_tracked_recursive=fallback_tracked_recursive,
    )


def persist_scan_checkpoint_if_full(
    *,
    account_id: int,
    drive_type: str,
    prep: ScanTargetPrep,
    static_signature: str | None,
    stats: Any,
) -> dict[str, Any] | None:
    if not prep.checkpoint_base_path or not prep.queue:
        return None
    scan_mod = _scan_facade()
    eff_cp_base = prep.checkpoint_base_path
    eff_cp_sig = prep.checkpoint_signature
    if prep.static_targets and all(bool(item_spec.is_static) for (_qfid, item_spec) in prep.queue):
        eff_cp_base = prep.static_targets[0].full_path
        eff_cp_sig = str(static_signature or "") or eff_cp_sig
    try:
        return scan_mod.save_lsdir_scan_checkpoint(
            int(account_id),
            str(drive_type or ""),
            base_path=eff_cp_base,
            signature=eff_cp_sig,
            pending_queue=scan_mod._serialize_queue_for_checkpoint(prep.queue),
            visited_keys=[[k[0], k[1]] for k in prep.visited_paths],
            scanned_dirs=stats.scanned_dirs,
            cached_items=stats.cached_items,
            failed_dirs=stats.failed_dirs,
        )
    except Exception as cp_exc:
        logger.warning("save lsdir scan checkpoint failed account_id=%s err=%s", account_id, cp_exc)
        return None


def finalize_scan_states(
    *,
    account_id: int,
    drive_type: str,
    prep: ScanTargetPrep,
    lsdir_scope: dict[str, Any],
    stats: Any,
    final_failed_queue: deque[tuple[str, Any]],
    aba_dirty_dirs: list[str],
    current_rps: float,
) -> Any:
    """扫盘结束收尾：保存顽固遗漏断点、入队 ABA 补刷、更新 static/lsdir 终态并失效预览计数缓存。"""
    scan_mod = _scan_facade()
    static_signature = lsdir_scope.get("static_signature")
    lsdir_signature = lsdir_scope.get("lsdir_signature")

    terminal_failed_checkpoint: dict[str, Any] | None = None
    if final_failed_queue and prep.checkpoint_base_path:
        saved_failed = scan_mod.save_lsdir_scan_checkpoint(
            int(account_id),
            str(drive_type or ""),
            base_path=prep.checkpoint_base_path,
            signature=prep.checkpoint_signature,
            pending_queue=scan_mod._serialize_queue_for_checkpoint(final_failed_queue),
            visited_keys=[[k[0], k[1]] for k in prep.visited_paths],
            scanned_dirs=stats.scanned_dirs,
            cached_items=stats.cached_items,
            failed_dirs=stats.failed_dirs,
        )
        if isinstance(saved_failed, dict):
            terminal_failed_checkpoint = saved_failed.get("checkpoint")
        stats.pending_dirs = len(final_failed_queue)
    else:
        stats.pending_dirs = 0

    stats.final_rps = round(current_rps, 3)
    if aba_dirty_dirs:
        clean_aba = [_normalize_parent_path(p) for p in aba_dirty_dirs[:32] if str(p or "").strip()]
        has_root = "/" in clean_aba
        rel_aba = [p.lstrip("/") for p in clean_aba if p != "/"]
        with scan_mod._running_accounts_lock:
            q = scan_mod._pending_targeted_scans.setdefault(int(account_id), [])
            if len(q) < 16:
                q.append(
                    {
                        "source": "aba_dirty_rescan",
                        "savepath": "/",
                        "relative_dir_paths": rel_aba if rel_aba else None,
                        "recursive_savepath": has_root,
                        "allow_static_path_rescan": False,
                        "include_static_base": False,
                    }
                )
    if stats.paused:
        paused_base = (
            prep.checkpoint_base_path
            or (
                prep.lsdir_targets[0].full_path
                if prep.lsdir_targets
                else (prep.static_targets[0].full_path if prep.static_targets else "/")
            )
        )
        scan_mod.mark_lsdir_scan_paused(
            int(account_id),
            str(drive_type or ""),
            base_path=paused_base,
            signature=prep.checkpoint_signature,
        )
        return stats

    has_incomplete = stats.failed_dirs > 0 or int(getattr(stats, "cliff_frozen_dirs", 0) or 0) > 0
    partial_err = (
        f"cliff_drop_frozen={stats.cliff_frozen_dirs}"
        if int(getattr(stats, "cliff_frozen_dirs", 0) or 0) > 0
        else f"partial_scan_failed_dirs={stats.failed_dirs}"
    )

    for spec in prep.static_targets:
        if not has_incomplete:
            scan_mod.mark_static_scan_completed(
                int(account_id),
                str(drive_type or ""),
                static_path=spec.full_path,
                signature=str(static_signature or "") or None,
            )
            if not prep.lsdir_targets and prep.checkpoint_base_path == spec.full_path:
                scan_mod.mark_lsdir_scan_completed(
                    int(account_id),
                    str(drive_type or ""),
                    base_path=spec.full_path,
                    signature=prep.checkpoint_signature,
                )
        else:
            scan_mod.mark_static_scan_failed(
                int(account_id),
                str(drive_type or ""),
                static_path=spec.full_path,
                signature=str(static_signature or "") or None,
                error=partial_err,
            )
            # F-m03: 纯静态递归账号不完整时同步把 lsdir_scan_state 从 running 标为 failed
            if not prep.lsdir_targets and prep.checkpoint_base_path == spec.full_path:
                scan_mod.mark_lsdir_scan_failed(
                    int(account_id),
                    str(drive_type or ""),
                    base_path=spec.full_path,
                    signature=prep.checkpoint_signature,
                    error=partial_err,
                    checkpoint=terminal_failed_checkpoint,
                )
    for spec in prep.lsdir_targets:
        if not has_incomplete:
            scan_mod.mark_lsdir_scan_completed(
                int(account_id),
                str(drive_type or ""),
                base_path=spec.full_path,
                signature=str(lsdir_signature or "") or None,
            )
        else:
            scan_mod.mark_lsdir_scan_failed(
                int(account_id),
                str(drive_type or ""),
                base_path=spec.full_path,
                signature=str(lsdir_signature or "") or None,
                error=partial_err,
                checkpoint=terminal_failed_checkpoint,
            )
    if prep.fallback_tracked_recursive and prep.checkpoint_base_path:
        if not has_incomplete:
            scan_mod.mark_lsdir_scan_completed(
                int(account_id),
                str(drive_type or ""),
                base_path=prep.checkpoint_base_path,
                signature=prep.checkpoint_signature,
            )
        else:
            scan_mod.mark_lsdir_scan_failed(
                int(account_id),
                str(drive_type or ""),
                base_path=prep.checkpoint_base_path,
                signature=prep.checkpoint_signature,
                error=partial_err,
                checkpoint=terminal_failed_checkpoint,
            )

    try:
        from app.services.dl302_strm_parts.preview import invalidate_account_media_count_cache

        invalidate_account_media_count_cache(int(account_id))
    except Exception as inv_exc:
        logger.debug("invalidate account media count cache skipped account_id=%s err=%s", account_id, inv_exc)

    return stats
