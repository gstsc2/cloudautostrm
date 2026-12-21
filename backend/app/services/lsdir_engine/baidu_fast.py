"""v2.47.0: 百度网盘二级目录分治 `listall` 极速扫盘模块。

设计要点：
1. 严禁直接对根目录 `/` 裸跑 `listall`（百度对超大根子树会静默截断或限流）；
2. 从 `base_path` 向下逐层 `ls_dir` 展开到二级子目录（depth 0 → depth 1 → depth 2），
   对每个二级子目录调用有界 `adapter.list_subtree_listall(subdir, max_pages=...)`；
3. 将 `listall` 返回的扁平后代列表严格按规范化父目录分组，保持路径型 `fid == full_path` 语义 100% 不变，
   并连同空子目录一起批量落库 `upsert_drive_account_lsdir_items`；
4. 任意二级子树若触及页数上限或接口报错（Fail-Closed `truncated=True`），绝不写入残缺快照，
   将其记录到 `fallback_subtrees` 交回标准 BFS 逐层兜底扫描。
"""

from __future__ import annotations

import logging
import posixpath
import threading
import time
from typing import Any, Callable

from sqlalchemy.exc import OperationalError

from app.db.session import SessionLocal
from app.services.drive_account_lsdir_cache import (
    _join_full_path,
    _normalize_parent_path,
    is_path_excluded,
    upsert_drive_account_lsdir_items,
)

logger = logging.getLogger(__name__)


def _read_scope(response, parent, *, recursive=False):
    """Reject incomplete or misplaced rows before splitting a subtree into sibling sets."""
    from .cliff_guard import extract_listing_items_strict
    from .completeness import require_complete

    try:
        items = extract_listing_items_strict("ls_dir", response, drive_type="baidu")
        if response.get("code") not in (0, "0"):
            return None, False
        prefix = parent.rstrip("/") + "/"
        dirs = {parent}
        parents = set()
        for row in items:
            path = _normalize_parent_path(str(row.get("path") or row.get("fid") or ""))
            if not path.startswith(prefix) or path == parent:
                return None, False
            parents.add(posixpath.dirname(path))
            if recursive and row.get("dir"):
                dirs.add(path)
        if not parents.issubset(dirs):
            return None, False
    except RuntimeError as exc:
        logger.info("baidu fast scan rejected listing path=%s err=%s", parent, exc)
        return None, False
    try:
        require_complete(response, drive_type="baidu", require_evidence=True)
    except RuntimeError:
        # Legacy adapters may return only rows. Never infer deletions from those.
        return items, False
    return items, True


def _persist_dir_groups(
    session_factory: Callable[[], Any],
    *,
    account_id: int,
    dir_groups: list[tuple[str, list[dict[str, Any]]]],
    prune_missing: bool,
    excluded_subtrees: tuple[str, ...],
    batch_size: int = 12,
    force_empty_overwrite: bool = False,
    cliff_frozen_out: list[str] | None = None,
    seen_gen: int | None = None,
) -> tuple[int, int]:
    """按小事务批量落库分组后的目录项，内置 SQLite 写锁退避重试与归零断崖保护。"""
    from app.services.drive_account_lsdir_cache import normalize_lsdir_items
    from app.services.lsdir_engine.cliff_guard import should_freeze_cliff_drop

    seen_gen = seen_gen if seen_gen is not None else time.time_ns() // 1000
    scanned_dirs = cached_items = 0
    for idx in range(0, len(dir_groups), max(1, int(batch_size or 12))):
        chunk = dir_groups[idx : idx + max(1, int(batch_size or 12))]
        last_exc: Exception | None = None
        for attempt in range(4):
            with session_factory() as db:
                try:
                    batch_dirs = 0
                    batch_items = 0
                    local_frozen: list[str] = []
                    for parent_dir, items in chunk:
                        norm_parent = _normalize_parent_path(parent_dir)
                        norm_items = normalize_lsdir_items(norm_parent, items)
                        if prune_missing:
                            frozen, existing_cnt = should_freeze_cliff_drop(
                                db,
                                account_id=int(account_id),
                                parent_fid=norm_parent,
                                parent_path=norm_parent,
                                incoming_count=len(norm_items),
                                force_empty_overwrite=bool(force_empty_overwrite),
                            )
                            if frozen:
                                local_frozen.append(norm_parent)
                                logger.warning(
                                    "baidu fast listall cliff-drop froze overwrite account_id=%s path=%s existing=%s",
                                    account_id,
                                    norm_parent,
                                    existing_cnt,
                                )
                                continue
                        # An omitted excluded root must not lose its cached descendants.
                        paths = {it["full_path"] for it in norm_items}
                        protected = any(posixpath.dirname(ex) == norm_parent and ex not in paths
                                        for ex in excluded_subtrees)
                        upserted = upsert_drive_account_lsdir_items(
                            db,
                            account_id=int(account_id),
                            drive_type="baidu",
                            parent_fid=norm_parent,
                            parent_path=norm_parent,
                            items=items, seen_gen=seen_gen, prune_missing=prune_missing and not protected,
                        )
                        batch_dirs += 1
                        batch_items += len(upserted)
                    db.commit()
                    if cliff_frozen_out is not None and local_frozen:
                        for fp in local_frozen:
                            if fp not in cliff_frozen_out:
                                cliff_frozen_out.append(fp)
                    scanned_dirs += batch_dirs
                    cached_items += batch_items
                    last_exc = None
                    break
                except OperationalError as exc:
                    db.rollback()
                    last_exc = exc
                    if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                        time.sleep(0.15 * (2 ** attempt))
                        continue
                    raise
                except Exception:
                    db.rollback()
                    raise
        if last_exc is not None:
            raise last_exc
    return scanned_dirs, cached_items


def _group_listall_descendants(
    subtree_root: str,
    raw_items: list[dict[str, Any]],
    *,
    excluded_subtrees: tuple[str, ...] = (),
) -> list[tuple[str, list[dict[str, Any]]]]:
    """v2.50.0 (B-04): 把 `listall` 扁平列表按父目录分组；精确命中 `excluded_subtrees` 根的目录
    在父目录组中予以保留（防父目录 upsert 差集回收抹除整个静态归档子树缓存），但绝不建该排除目录自身的落库组也不处理其后代。
    """
    norm_root = _normalize_parent_path(subtree_root)
    norm_excluded = tuple(
        _normalize_parent_path(ex)
        for ex in (excluded_subtrees or ())
        if str(ex or "").strip() and _normalize_parent_path(ex) != "/"
    )
    excluded_exact_set = set(norm_excluded)
    grouped: dict[str, list[dict[str, Any]]] = {norm_root: []}
    root_prefix = f"{norm_root}/"

    def _is_strict_descendant_of_excluded(path_val: str) -> bool:
        return any(path_val.startswith(ex + "/") for ex in norm_excluded)

    for item in raw_items or []:
        if not isinstance(item, dict):
            continue
        raw_path = str(item.get("path") or item.get("fid") or "").strip()
        if not raw_path:
            continue
        item_path = _normalize_parent_path(raw_path)
        if item_path == norm_root or not item_path.startswith(root_prefix):
            continue
        if _is_strict_descendant_of_excluded(item_path):
            continue
        parent_dir = _normalize_parent_path(posixpath.dirname(item_path) or "/")
        if is_path_excluded(parent_dir, norm_excluded):
            continue
        is_excluded_root = item_path in excluded_exact_set
        normalized_item = dict(item)
        normalized_item["fid"] = item_path
        normalized_item["path"] = item_path
        if not str(normalized_item.get("file_name") or "").strip():
            normalized_item["file_name"] = posixpath.basename(item_path)
        grouped.setdefault(parent_dir, []).append(normalized_item)
        # 精确命中排除根时仅在父目录保留条目，严禁创建该排除目录的落库组（保护其下存量静态缓存）
        if bool(normalized_item.get("dir")) and not is_excluded_root:
            grouped.setdefault(item_path, [])

    # 按路径深度从浅到深落库，确保父目录先于子目录存在
    ordered_parents = sorted(grouped.keys(), key=lambda p: (p.count("/"), p))
    return [(parent_dir, grouped[parent_dir]) for parent_dir in ordered_parents]


def scan_baidu_divided_listall(
    adapter: Any,
    *,
    account_id: int,
    base_path: str,
    excluded_subtrees: tuple[str, ...] = (),
    max_pages_per_subtree: int = 100,
    cancel_event: threading.Event | None = None,
    progress_hook: Callable[[dict[str, Any]], None] | None = None,
    session_factory: Callable[[], Any] | None = None,
    force_empty_overwrite: bool = False,
) -> dict[str, Any]:
    """执行百度网盘二级目录分治 `listall` 扫描。

    返回 dict:
      - `ok`: bool（基础层级成功展开且无致命错误）
      - `scanned_dirs`: int
      - `cached_items`: int
      - `fallback_subtrees`: list[str]（触及页上限或报错需回退标准 BFS 的子目录路径）
      - `paused`: bool
      - `error`: str
    """
    norm_base = _normalize_parent_path(base_path)
    sf = session_factory or SessionLocal
    result: dict[str, Any] = {
        "ok": False,
        "scanned_dirs": 0,
        "cached_items": 0,
        "fallback_subtrees": [],
        "cliff_frozen_paths": [],
        "paused": False,
        "error": "",
    }
    if not hasattr(adapter, "list_subtree_listall") or not hasattr(adapter, "ls_dir"):
        result["error"] = "adapter_missing_listall"
        result["fallback_subtrees"] = [norm_base]
        return result

    def _is_cancelled() -> bool:
        return bool(cancel_event is not None and cancel_event.is_set())

    def _emit_progress(current_path: str, pending_dirs: int) -> None:
        if progress_hook is None:
            return
        payload = {
            "scanned_dirs": result["scanned_dirs"],
            "cached_items": result["cached_items"],
            "pending_dirs": max(0, int(pending_dirs)),
            "current_path": current_path,
        }
        try:
            progress_hook(payload)
        except TypeError:
            # v2.51.0: 对齐 drive_account_lsdir_scan 的 3 参 (ScanStats, current_path, queue_len) 回调签名
            from types import SimpleNamespace

            try:
                stats_ns = SimpleNamespace(
                    scanned_dirs=int(result["scanned_dirs"]),
                    cached_items=int(result["cached_items"]),
                )
                progress_hook(stats_ns, current_path, max(0, int(pending_dirs)))  # type: ignore[misc]
            except Exception as exc2:
                logger.debug("baidu fast listall 3-arg progress_hook skipped: %s", exc2)
        except Exception as exc:
            logger.debug("baidu fast listall progress_hook skipped: %s", exc)

    # 1. Depth 0: ls_dir(norm_base)
    if _is_cancelled():
        result["paused"] = True
        return result
    root_res = adapter.ls_dir(norm_base, max_items=0)
    root_items, complete = _read_scope(root_res, norm_base)
    if root_items is None:
        result["error"] = "百度网盘根目录列表不完整"
        result["fallback_subtrees"] = [norm_base]
        return result
    seen_gen = time.time_ns() // 1000
    sd, ci = _persist_dir_groups(
        sf,
        account_id=account_id,
        dir_groups=[(norm_base, root_items)],
        prune_missing=complete, excluded_subtrees=excluded_subtrees, seen_gen=seen_gen,
        force_empty_overwrite=bool(force_empty_overwrite),
        cliff_frozen_out=result["cliff_frozen_paths"],
    )
    result["scanned_dirs"] += sd
    result["cached_items"] += ci

    level1_dirs: list[str] = []
    for it in root_items:
        if not isinstance(it, dict) or not bool(it.get("dir")):
            continue
        p = _normalize_parent_path(str(it.get("path") or it.get("fid") or _join_full_path(norm_base, str(it.get("file_name") or ""))))
        if p != norm_base and not is_path_excluded(p, excluded_subtrees):
            level1_dirs.append(p)
    _emit_progress(norm_base, len(level1_dirs))

    # 2. Depth 1: ls_dir each level-1 directory to split into level-2 subtrees
    level2_dirs: list[str] = []
    for idx, l1_path in enumerate(level1_dirs):
        if _is_cancelled():
            result["paused"] = True
            result["fallback_subtrees"].extend(level1_dirs[idx:])
            result["fallback_subtrees"].extend(level2_dirs)
            return result
        l1_res = adapter.ls_dir(l1_path, max_items=0)
        l1_items, complete = _read_scope(l1_res, l1_path)
        if l1_items is None:
            result["fallback_subtrees"].append(l1_path)
            continue
        sd, ci = _persist_dir_groups(
            sf,
            account_id=account_id,
            dir_groups=[(l1_path, l1_items)],
            force_empty_overwrite=bool(force_empty_overwrite),
            prune_missing=complete, excluded_subtrees=excluded_subtrees, seen_gen=seen_gen,
            cliff_frozen_out=result["cliff_frozen_paths"],
        )
        result["scanned_dirs"] += sd
        result["cached_items"] += ci
        for it in l1_items:
            if not isinstance(it, dict) or not bool(it.get("dir")):
                continue
            p = _normalize_parent_path(str(it.get("path") or it.get("fid") or _join_full_path(l1_path, str(it.get("file_name") or ""))))
            if p != l1_path and not is_path_excluded(p, excluded_subtrees):
                level2_dirs.append(p)
        _emit_progress(l1_path, (len(level1_dirs) - idx - 1) + len(level2_dirs))

    # 3. Depth 2+: bounded listall per level-2 subtree (Fail-Closed fallback to BFS if truncated/failed)
    for idx, l2_path in enumerate(level2_dirs):
        if _is_cancelled():
            result["paused"] = True
            result["fallback_subtrees"].extend(level2_dirs[idx:])
            return result
        sub_res = adapter.list_subtree_listall(l2_path, max_pages=max_pages_per_subtree)
        raw_descendants, complete = _read_scope(sub_res, l2_path, recursive=True)
        if raw_descendants is None or not complete:
            logger.info(
                "baidu divided listall fallback to BFS account_id=%s subtree=%s reason=%s",
                account_id,
                l2_path,
                "incomplete_or_failed",
            )
            result["fallback_subtrees"].append(l2_path)
            continue
        dir_groups = _group_listall_descendants(
            l2_path,
            raw_descendants,
            excluded_subtrees=excluded_subtrees,
        )
        sd, ci = _persist_dir_groups(
            sf,
            account_id=account_id,
            dir_groups=dir_groups,
            force_empty_overwrite=bool(force_empty_overwrite),
            prune_missing=complete, excluded_subtrees=excluded_subtrees, seen_gen=seen_gen,
            cliff_frozen_out=result["cliff_frozen_paths"],
        )
        result["scanned_dirs"] += sd
        result["cached_items"] += ci
        _emit_progress(l2_path, len(level2_dirs) - idx - 1)

    result["ok"] = True
    return result
