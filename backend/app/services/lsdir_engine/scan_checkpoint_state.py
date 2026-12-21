"""v2.58.0 (P3-1): 目录扫盘目标准备、断点恢复与收尾状态机（从 drive_account_lsdir_scan._refresh_account_paths 薄拆）。"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import logging
import threading
from typing import Any, Callable

from app.services.drive_account_lsdir_cache import (
    _normalize_parent_path,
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
    scoped: bool = False
    requested: tuple = ()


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
    if cp.get("truncated") or cp.get("resume_partial") or len(restored_q) < int(cp.get("queue_total") or 0):
        stats.resume_partial = True
    return True


class _RemoteDirectoryMissing(FileNotFoundError):
    status_code = 404


def _walk_directory(root, path, drive_type, list_children):
    """Use the caller's bounded listing at every level, including the first."""
    from app.services.drive_account_lsdir_cache import _bool_is_dir, _pick_fid, _pick_name

    parent = root
    for name in path.strip("/").split("/"):
        matches = [row for row in list_children(parent) if _pick_name(row) == name]
        if len(matches) != 1 or not _bool_is_dir(matches[0]) or matches[0].get("type_unknown"):
            return None
        row = matches[0]
        fid = _pick_fid(row)
        if not fid or fid in (root, parent):
            return None
        if drive_type in ("115", "123pan") and not (fid.isascii() and fid.isdigit() and not fid.startswith("0")):
            return None
        if any(str(row[k]).strip() != parent for k in ("parent_fid", "pid", "parent_id", "pdir_fid", "cid")
               if row.get(k) is not None):
            return None
        parent = fid
    return parent


def _resolve_dir_fid(adapter, dir_path: str, *, raise_on_error: bool = False, live_dirs_only: bool = False,
                     list_children: Callable[[str], list[dict]] | None = None, drive_type: str = "") -> str | None:
    normalized_path = _normalize_parent_path(dir_path)
    drive_type = drive_type or str(getattr(adapter, "DRIVE_TYPE", "") or "")
    # These three providers resolve paths directly without enumerating siblings.
    walk = list_children is not None and drive_type not in {"quark", "uc", "openlist"}
    if normalized_path == "/" or walk:
        from app.services.lsdir_engine.profiles import get_drive_scan_profile
        root = str(get_drive_scan_profile(drive_type).root_fid or "0")
        if normalized_path == "/":
            return root
        return _walk_directory(root, normalized_path, drive_type, list_children)
    try:
        options = {"live_dirs_only": True} if live_dirs_only and drive_type in {"123pan", "cloud139"} else {}
        fid_list = adapter.get_fids([normalized_path], **options) or []
    except Exception as exc:
        logger.debug("resolve dir fid failed path=%s err=%s", normalized_path, exc)
        if raise_on_error:
            raise
        return None
    if raise_on_error and isinstance(fid_list, (list, tuple)) and len(fid_list) == 1:
        row = fid_list[0]
        if isinstance(row, dict) and str(row.get("code")) == "404" and not row.get("fid"):
            path = row.get("file_path") or row.get("path") or row.get("filePath") or row.get("full_path")
            if path and _normalize_parent_path(path) == normalized_path:
                raise _RemoteDirectoryMissing(normalized_path)
    matches = set()
    for item in fid_list:
        if not isinstance(item, dict) or item.get("code") not in (None, 0, "0"):
            continue
        raw = item.get("file_path") or item.get("path") or item.get("filePath") or item.get("full_path")
        if raw and _normalize_parent_path(raw) == normalized_path and item.get("fid"):
            matches.add(str(item["fid"]).strip())
    return matches.pop() if len(matches) == 1 else None


def _deleted_parent_confirmed(scan_mod, adapter, path, bases):
    # 只用完整、成功的父级清单证明目录已消失。
    import inspect
    import posixpath
    # 清空一串空目录时直属父级也可能已删除。最多回溯到本次命中的扫描根。
    while path not in bases and any(path.startswith(root.rstrip("/") + "/") for root in bases):
        parent, name = posixpath.split(path)
        if not name or parent == path:
            return False
        fid = scan_mod._resolve_dir_fid(adapter, parent, raise_on_error=True)
        if fid:
            break
        path = parent
    else:
        return False
    params = inspect.signature(adapter.ls_dir).parameters
    options = {"max_items": 0}
    if "refresh" in params or any(p.kind == p.VAR_KEYWORD for p in params.values()):
        options["refresh"] = True
    response = adapter.ls_dir(fid, **options)
    from .completeness import require_complete
    require_complete(response, require_evidence=True)
    rows = scan_mod._extract_listing_items("ls_dir", response)
    return all(row.get("file_name") and row["file_name"] != name for row in rows)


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
    bases = {_normalize_parent_path(p) for p in (lsdir_scope.get("cache_base_paths") or [cache_base_path]) if p}
    if lsdir_scope.get("verify_deleted_parent"):
        bases.update(_normalize_parent_path(p) for p in lsdir_scope.get("strm_base_paths", ()) if p)
    requested = {_normalize_parent_path(sp.full_path) for sp in target_paths if sp.recursive}
    previous = scan_mod.load_lsdir_scan_state(int(account_id), drive_type) or {}
    scoped = bool(lsdir_scope.get("targeted") or bases - requested or (
        not bases and previous.get("base_path") and _normalize_parent_path(previous["base_path"]) not in requested
    ))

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
        if scoped:
            pass  # Targeted refreshes never own the shared account checkpoint.
        elif normalized_spec.is_static:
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
        try:
            fid = scan_mod._resolve_dir_fid(adapter, normalized_path, raise_on_error=True)
            if not fid and scoped and lsdir_scope.get("verify_deleted_parent") and _deleted_parent_confirmed(
                    scan_mod, adapter, normalized_path, bases):
                stats.missing_roots.append(normalized_path)
        except Exception as exc:
            if scoped and getattr(getattr(exc, "response", exc), "status_code", None) == 404:
                stats.missing_roots.append(normalized_path)
            from app.core.net_safety import scrub_sensitive_text
            logger.warning("resolve scan root failed account=%s err=%s", account_id, scrub_sensitive_text(str(exc)))
            fid = None
        if not fid:
            # Empty get_fids is ambiguous on every adapter. Never infer a subtree deletion.
            stats.failed_dirs += 1
            stats.failed_dir_paths.append(normalized_path)
            if not scoped and scan_mod.scan_is_complete(account_id=account_id, drive_type=drive_type):
                scan_mod.mark_lsdir_scan_failed(account_id, drive_type, base_path=cache_base_path or normalized_path,
                                               signature=lsdir_signature, error="unresolved_scan_root")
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
        if not scoped and scan_mod._try_115_fast_flat_prefill(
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

    if scoped:
        return ScanTargetPrep(queue, visited_paths, [], [], None, None, None, False, True, tuple(target_paths))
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
        fallback_tracked_recursive=fallback_tracked_recursive, requested=tuple(target_paths),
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
            resume_partial=stats.resume_partial,
        )
    except Exception as cp_exc:
        logger.warning("save lsdir scan checkpoint failed account_id=%s err=%s", account_id, cp_exc)
        return None


def _enqueue_aba_rescans(scan_mod, account_id, dirty, prep, scope):
    declared = prep.lsdir_targets + prep.static_targets
    specs = prep.requested or tuple(declared)
    configured = set(scope.get("cache_base_paths") or ())
    configured.update(p for p in (scope.get("cache_base_path"), scope.get("static_cache_base_path")) if p)
    configured = {_normalize_parent_path(p) for p in configured if p}
    declared_paths = {_normalize_parent_path(sp.full_path): bool(sp.recursive) for sp in declared}
    dirty = sorted({_normalize_parent_path(p) for p in dirty})
    static = scope.get("static_cache_base_path")
    static = _normalize_parent_path(static) if static else None
    targets = {}
    # Legacy non-recursive scans without configured roots use a root-relative queue entry.
    relative_only = not configured and not scope.get("targeted") and not declared
    for spec in specs:
        base = _normalize_parent_path(spec.full_path)
        if relative_only and not spec.recursive and base != "/" and base in dirty:
            targets[base] = False
            continue
        if base not in configured and base not in declared_paths and not any(
            root != "/" and base.startswith(root.rstrip("/") + "/") for root in configured
        ):
            continue
        if configured and base == "/" and "/" not in configured:
            continue
        for raw in dirty:
            path = _normalize_parent_path(raw)
            if path == "/" or path == base:
                targets[base] = bool(spec.recursive and (base != "/" or not scope.get("targeted") and declared_paths.get(base)))
            elif spec.recursive and path.startswith(base.rstrip("/") + "/") and not is_path_excluded(path, spec.excluded_subtrees):
                targets[path] = True
    if "/" in dirty:
        for root in sorted(configured):
            if root != "/":
                targets.setdefault(root, declared_paths.get(root, False))
    with scan_mod._running_accounts_lock:
        q = scan_mod._pending_targeted_scans.setdefault(int(account_id), [])
        for path, recursive in targets.items():
            item = dict(source="aba_dirty_rescan", savepath=path, relative_dir_paths=None,
                        recursive_savepath=recursive, allow_static_path_rescan=bool(static and (
                            path == static or path.startswith(static.rstrip("/") + "/"))),
                        include_static_base=False)
            if relative_only and not recursive and path != "/":
                item.update(savepath="/", relative_dir_paths=[path.lstrip("/")])
            if len(q) >= 16:
                break
            if item not in q:
                q.append(item)


def complete_strm_full_scan(account_id, drive_type, dynamic, static, covered, previous):
    """Publish only a complete set of root scans, never race another checkpoint owner."""
    scan = _scan_facade()
    roots = [_normalize_parent_path(p) for p in dynamic if p]
    expected = set(roots)
    if static:
        expected.add(_normalize_parent_path(static))
    if not expected or not expected.issubset({_normalize_parent_path(p) for p in covered}):
        return
    with scan._running_accounts_lock:
        if account_id in scan._running_accounts or scan.load_lsdir_scan_state(account_id, drive_type) != previous:
            return
        if static:
            scan.mark_static_scan_completed(account_id, drive_type, static_path=static,
                                       signature=scan._build_static_signature(account_id, drive_type, static))
        scan.mark_lsdir_scan_completed(account_id, drive_type, base_path=roots[0] if roots else static,
                                   signature=scan._build_lsdir_signature(account_id, drive_type, ",".join(roots) or static))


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
            resume_partial=stats.resume_partial,
        )
        if isinstance(saved_failed, dict):
            terminal_failed_checkpoint = saved_failed.get("checkpoint")
        stats.pending_dirs = len(final_failed_queue)
    else:
        stats.pending_dirs = 0

    stats.final_rps = round(current_rps, 3)
    if aba_dirty_dirs:
        _enqueue_aba_rescans(scan_mod, account_id, aba_dirty_dirs, prep, lsdir_scope)
    if prep.scoped:
        if scan_mod.scan_is_complete(stats) and stats.scanned_dirs and not final_failed_queue and not stats.resume_partial:
            stats.covered_roots = tuple(sp.full_path for sp in prep.requested if sp.recursive and not sp.excluded_subtrees)
        return stats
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

    has_incomplete = stats.resume_partial or not scan_mod.scan_is_complete(stats)
    partial_err = (
        f"cliff_drop_frozen={stats.cliff_frozen_dirs}"
        if int(getattr(stats, "cliff_frozen_dirs", 0) or 0) > 0
        else f"partial_scan_failed_dirs={stats.failed_dirs}"
    )
    if stats.resume_partial:
        partial_err += " resume_partial"
    if stats.aba_stale:
        partial_err += f" aba_stale={stats.aba_skipped_dirs}"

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
