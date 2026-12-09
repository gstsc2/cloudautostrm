"""v2.50.0 (Phase 3 Hardened): STRM 变动目录折叠与 Emby/Jellyfin 精准局部刷新调度器。

加固要点（B-06 / B-08 / M-08）：
1. `collapse_dirty_dirs` 严禁将超限目录或 `"."` 上卷为 `/strm` 根路径；
   - 默认最浅保留 `root_depth + min_depth_offset`（至少 `root_depth + 1`），绝不触发整根扫描；
   - `Deleted` 严格禁止发送 `root_norm` 或单账号顶层根目录（防 Emby 整库清空！）；
   - 超 `max_dirs` 上限时按每批 `max_dirs` 分批推送，而非粗暴折叠到根。
2. 独立单飞后台执行器（`_MEDIA_REFRESH_EXECUTOR`，不与 `_STRM_SYNC_EXECUTOR` 争抢线程），支持优雅停机与 `.submit()` 异常状态回滚；
3. 三段短会话：透传 `strm_root_dir` 给 `media_post.refresh` 执行精确前缀替换（杜绝 `/vol1/strm/strm/...` 双拼），并在 `MediaRefreshLog` 留痕 `source_trigger`、映射路径与 HTTP 状态。
"""

from __future__ import annotations

import logging
import posixpath
import threading
from typing import Any, Sequence

from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

DEFAULT_MAX_DIRTY_DIRS = 30

_MEDIA_REFRESH_LOCK = threading.Lock()
_MEDIA_REFRESH_RUNNING = False
_MEDIA_REFRESH_SHUTDOWN = threading.Event()
_MEDIA_REFRESH_PENDING: dict[str, Any] = {
    "root_dir": "/strm",
    "changed_dirs": set(),
    "removed_dirs": set(),
    "trigger": "strm_sync",
}


def shutdown_media_refresh_executor(*, wait: bool = False) -> None:
    """服务退出时通知媒体库局部刷新任务协作停止（兼容钩子）。"""
    _ = wait
    _MEDIA_REFRESH_SHUTDOWN.set()


def _norm_posix(path: str) -> str:
    raw = str(path or "").replace("\\", "/").strip()
    if not raw:
        return ""
    norm = posixpath.normpath(raw)
    if norm in (".", ""):
        return ""
    return norm


def collapse_dirty_dirs(
    root_dir: str,
    rel_dirs: Sequence[str] | set[str],
    *,
    max_dirs: int = DEFAULT_MAX_DIRTY_DIRS,
    allow_root: bool = False,
    min_depth_offset: int = 1,
) -> list[str]:
    """将 STRM 变动相对目录转为绝对路径、剪枝冗余子目录，并在超限时逐级向上收敛，
    绝不越过 `root_depth + min_depth_offset`（彻底禁止上卷为 `/strm` 根路径）。
    """
    root_norm = _norm_posix(root_dir) or "/strm"
    if not root_norm.startswith("/"):
        root_norm = "/" + root_norm
    root_norm = root_norm.rstrip("/") or "/"
    cap = max(1, int(max_dirs or DEFAULT_MAX_DIRTY_DIRS))

    abs_paths: set[str] = set()
    for raw in rel_dirs or ():
        rel = str(raw or "").replace("\\", "/").strip("/")
        if not rel or rel in (".", ".."):
            if allow_root:
                abs_paths.add(root_norm)
            continue
        parts = [p for p in rel.split("/") if p and p not in (".", "..")]
        if not parts:
            if allow_root:
                abs_paths.add(root_norm)
            continue
        joined = root_norm if root_norm != "/" else ""
        abs_paths.add(f"{joined}/{'/'.join(parts)}")

    if not abs_paths:
        return []

    def _prune_descendants(paths: set[str]) -> set[str]:
        ordered = sorted(paths, key=lambda p: (p.count("/"), p))
        kept: list[str] = []
        for cand in ordered:
            if any(cand == anc or (anc == "/" or cand.startswith(anc + "/")) for anc in kept):
                continue
            kept.append(cand)
        return set(kept)

    current = _prune_descendants(abs_paths)
    root_depth = 0 if root_norm == "/" else root_norm.count("/")
    min_allowed_depth = root_depth + max(0 if allow_root else 1, int(min_depth_offset))

    while len(current) > cap:
        max_depth = max((0 if p == "/" else p.count("/")) for p in current)
        if max_depth <= min_allowed_depth:
            break
        collapsed: set[str] = set()
        for p in current:
            depth = 0 if p == "/" else p.count("/")
            if depth == max_depth and depth > min_allowed_depth:
                parent = posixpath.dirname(p) or "/"
                if len(parent) <= len(root_norm):
                    collapsed.add(p)
                else:
                    collapsed.add(parent)
            else:
                collapsed.add(p)
        next_set = _prune_descendants(collapsed)
        if next_set == current:
            break
        current = next_set

    return sorted(current)


def refresh_media_for_strm_dirty_dirs(
    db: Session,
    *,
    root_dir: str,
    changed_dirs: Sequence[str] | set[str],
    removed_dirs: Sequence[str] | set[str] | None = None,
    trigger: str = "strm_sync",
    max_dirs: int = DEFAULT_MAX_DIRTY_DIRS,
) -> dict[str, Any]:
    """对 STRM 变动目录集合执行安全折叠并按批次触发外部媒体库精准局部刷新（绝不发送 Deleted /strm）。"""
    from app.services.media_post.refresh import refresh_dirty_dirs_enabled

    root_norm = _norm_posix(root_dir) or "/strm"
    if not root_norm.startswith("/"):
        root_norm = "/" + root_norm
    root_norm = root_norm.rstrip("/") or "/"
    root_depth = 0 if root_norm == "/" else root_norm.count("/")
    batch_cap = max(1, int(max_dirs or DEFAULT_MAX_DIRTY_DIRS))

    # 绝不上卷到 root_norm 或账号顶层 /strm/<account>（AGENTS §8.4：min_depth_offset=2，超限由下方分批发送承载）
    created_abs = collapse_dirty_dirs(root_norm, changed_dirs or (), max_dirs=batch_cap, allow_root=False, min_depth_offset=2)
    removed_list = list(removed_dirs or ())
    removed_abs_raw = collapse_dirty_dirs(
        root_norm,
        removed_list,
        max_dirs=max(batch_cap, len(removed_list) + 1),
        allow_root=False,
        min_depth_offset=2,
    )
    created_set = set(created_abs)
    deleted_only_abs = [
        p
        for p in removed_abs_raw
        if p not in created_set and p != root_norm and p.count("/") >= root_depth + 2
    ]
    if not created_abs and not deleted_only_abs:
        return {"ok": True, "skipped": True, "reason": "no_dirty_dirs", "paths": [], "deleted_paths": []}

    # 若折叠后路径数仍 > batch_cap，按 batch_cap 分批发送而非上卷到根目录
    total_targets = 0
    total_success = 0
    total_failed = 0
    all_target_entries: list[dict[str, Any]] = []
    batch_pairs: list[tuple[list[str], list[str]]] = []

    c_idx = 0
    d_idx = 0
    while c_idx < len(created_abs) or d_idx < len(deleted_only_abs):
        c_chunk = created_abs[c_idx : c_idx + batch_cap]
        c_idx += len(c_chunk)
        rem_cap = max(0, batch_cap - len(c_chunk))
        d_chunk = deleted_only_abs[d_idx : d_idx + rem_cap] if rem_cap > 0 else []
        d_idx += len(d_chunk)
        if not c_chunk and not d_chunk:
            d_chunk = deleted_only_abs[d_idx : d_idx + batch_cap]
            d_idx += len(d_chunk)
        batch_pairs.append((c_chunk, d_chunk))

    last_res: dict[str, Any] = {"ok": True, "total": 0, "success": 0, "failed": 0, "targets": []}
    for c_chunk, d_chunk in batch_pairs:
        res = refresh_dirty_dirs_enabled(
            db,
            paths=c_chunk,
            deleted_paths=d_chunk,
            trigger="post_process",
            strm_root_dir=root_norm,
            source_trigger=trigger,
        )
        last_res = res
        total_targets = max(total_targets, int(res.get("total") or 0))
        total_success += int(res.get("success") or 0)
        total_failed += int(res.get("failed") or 0)
        all_target_entries.extend(res.get("targets") or [])

    if len(batch_pairs) == 1:
        last_res["paths"] = created_abs
        last_res["deleted_paths"] = deleted_only_abs
        last_res["source_trigger"] = trigger
        return last_res

    return {
        "ok": total_failed == 0,
        "total": total_targets,
        "success": total_success,
        "failed": total_failed,
        "batches": len(batch_pairs),
        "targets": all_target_entries,
        "paths": created_abs,
        "deleted_paths": deleted_only_abs,
        "source_trigger": trigger,
    }


def schedule_async_dirty_dir_media_refresh(
    *,
    root_dir: str,
    changed_dirs: Sequence[str] | set[str],
    removed_dirs: Sequence[str] | set[str] | None = None,
    trigger: str = "strm_sync",
    max_dirs: int = DEFAULT_MAX_DIRTY_DIRS,
) -> bool:
    """独立单飞合并调度 Emby/Jellyfin 变动目录局部刷新（绝不阻塞 STRM 落盘与配置保存）。"""
    global _MEDIA_REFRESH_RUNNING
    if _MEDIA_REFRESH_SHUTDOWN.is_set():
        return False
    c_set = {str(d).replace("\\", "/").strip("/") for d in (changed_dirs or ()) if str(d or "").strip() and str(d).strip() != "."}
    r_set = {str(d).replace("\\", "/").strip("/") for d in (removed_dirs or ()) if str(d or "").strip() and str(d).strip() != "."}
    if not c_set and not r_set:
        return False

    with _MEDIA_REFRESH_LOCK:
        _MEDIA_REFRESH_PENDING["root_dir"] = str(root_dir or "/strm")
        _MEDIA_REFRESH_PENDING["changed_dirs"].update(c_set)
        _MEDIA_REFRESH_PENDING["removed_dirs"].update(r_set)
        _MEDIA_REFRESH_PENDING["trigger"] = str(trigger or "strm_sync")
        if _MEDIA_REFRESH_RUNNING:
            return False
        _MEDIA_REFRESH_RUNNING = True

    def _worker() -> None:
        global _MEDIA_REFRESH_RUNNING
        from app.db.session import SessionLocal

        while True:
            if _MEDIA_REFRESH_SHUTDOWN.is_set():
                with _MEDIA_REFRESH_LOCK:
                    _MEDIA_REFRESH_RUNNING = False
                return
            with _MEDIA_REFRESH_LOCK:
                cur_root = str(_MEDIA_REFRESH_PENDING["root_dir"] or "/strm")
                cur_changed = set(_MEDIA_REFRESH_PENDING["changed_dirs"])
                cur_removed = set(_MEDIA_REFRESH_PENDING["removed_dirs"])
                cur_trigger = str(_MEDIA_REFRESH_PENDING["trigger"] or "strm_sync")
                _MEDIA_REFRESH_PENDING["changed_dirs"].clear()
                _MEDIA_REFRESH_PENDING["removed_dirs"].clear()
                if not cur_changed and not cur_removed:
                    _MEDIA_REFRESH_RUNNING = False
                    return
            try:
                with SessionLocal() as bg_db:
                    res = refresh_media_for_strm_dirty_dirs(
                        bg_db,
                        root_dir=cur_root,
                        changed_dirs=cur_changed,
                        removed_dirs=cur_removed,
                        trigger=cur_trigger,
                        max_dirs=max_dirs,
                    )
                    bg_db.commit()
                    logger.info(
                        "strm dirty-dir media refresh done trigger=%s ok=%s targets=%s dirs=%s",
                        cur_trigger,
                        res.get("ok"),
                        res.get("total", 0),
                        len(res.get("paths") or []) + len(res.get("deleted_paths") or []),
                    )
            except Exception:
                logger.exception("strm dirty-dir media refresh failed trigger=%s", cur_trigger)

    try:
        from app.services.background_jobs import background_job_manager

        background_job_manager.submit(
            "media_refresh",
            lambda _ctx: _worker(),
            name=f"媒体库局部刷新:{trigger}",
            max_concurrency=1,
            stoppable=False,
        )
    except Exception as exc:
        with _MEDIA_REFRESH_LOCK:
            _MEDIA_REFRESH_RUNNING = False
        logger.warning("submit async dirty-dir media refresh failed: %s", exc)
        return False
    return True
