"""v2.49.0 / v2.53.0: 115 网盘 PB 级流式扁平拉取全量极速建库引擎（`show_dir=0 & cur=0` + 流式落库 + 页级断点续扫）。

核心原理（对标 p115client::fs_files + P115StrmHelper 极速首扫）：
1. 调用 `adapter.list_subtree_files_flat(root_fid, start_offset=..., on_page_items=...)` 跨全部子目录流式拉取文件
   （Web 每页 1,150 条 / OpenAPI 每页 200 条，页上限提升至 2,000 页，覆盖 230 万+ 文件），
   每攒满一批（默认 5,000 文件）即解析父目录面包屑、分小事务落库并立即释放内存，彻底消除 PB 大库 RAM 尖峰；
2. 维护页级断点（`flat_115_{account_id}_{hash}.json`）：中途手动暂停或遇突发异常后，下次可直接从断点 `offset` 续扫，
   避免已拉取几十万条进度作废；
3. 流式阶段使用 `prune_missing=False` 防跨页同目录文件互删；仅当从 `offset=0` 起始且 100% 无截断、无遗漏目录反查、
   无 `**` 风控目录完整收官后，才在受控 `base_path` 作用域内（严守 `excluded_subtrees` 保护）清理远端已删旧缓存行；
4. Fail-Closed 护栏：扁平拉取超页截断、接口致命报错、目录反查超预算或检测到 115 `**` 风控目录时，
   立即返回 `fallback_subtrees=[base_path]`，无缝交回标准 BFS 逐层兜底。
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import inspect
import json
import logging
import os
import threading
import time
from typing import Any, Callable
import uuid

from sqlalchemy import delete, select
from sqlalchemy.exc import OperationalError

from app.db.session import SessionLocal
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services.drive_account_lsdir_cache import (
    _escape_like,
    _normalize_parent_path,
    is_path_excluded,
    upsert_drive_account_lsdir_items,
)
from app.services.drive_account_lsdir_static_state import ensure_drive_account_lsdir_scan_state_dir

logger = logging.getLogger(__name__)

_DEFAULT_MAX_PAGES = 2000
_DEFAULT_MAX_DIR_LOOKUPS = 50000
_BATCH_DIRS_PER_TX = 12
_STREAM_FLUSH_FILES = 5000
_PRUNE_CURSOR_BATCH = 4000


def _is_risk_control_path(path: str) -> bool:
    for seg in str(path or "").split("/"):
        s = seg.strip()
        if s == "**" or s.startswith("**"):
            return True
    return False


def _flat_checkpoint_path(account_id: int, root_fid: str, norm_base: str) -> str:
    key = hashlib.sha1(f"{int(account_id)}:{root_fid}:{norm_base}".encode("utf-8", errors="replace")).hexdigest()[:12]
    return os.path.join(ensure_drive_account_lsdir_scan_state_dir(), f"flat_115_{int(account_id)}_{key}.json")


def load_115_flat_checkpoint(account_id: int, root_fid: str, base_path: str) -> dict[str, Any] | None:
    norm_base = _normalize_parent_path(base_path)
    path = _flat_checkpoint_path(account_id, str(root_fid or "0"), norm_base)
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return None
        if str(data.get("root_fid") or "") != str(root_fid or "0") or str(data.get("base_path") or "") != norm_base:
            return None
        if int(data.get("next_offset") or 0) <= 0:
            return None
        return data
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        logger.debug("load 115 flat checkpoint skipped path=%s err=%s", path, exc)
        return None


def _save_115_flat_checkpoint(
    account_id: int,
    root_fid: str,
    base_path: str,
    *,
    next_offset: int,
    pages_done: int,
    flat_files: int,
    total_count: int,
) -> None:
    norm_base = _normalize_parent_path(base_path)
    path = _flat_checkpoint_path(account_id, str(root_fid or "0"), norm_base)
    payload = {
        "account_id": int(account_id),
        "root_fid": str(root_fid or "0"),
        "base_path": norm_base,
        "next_offset": max(0, int(next_offset or 0)),
        "pages_done": max(0, int(pages_done or 0)),
        "flat_files": max(0, int(flat_files or 0)),
        "total_count": max(0, int(total_count or 0)),
        "saved_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:6]}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError as exc:
        logger.debug("save 115 flat checkpoint skipped path=%s err=%s", path, exc)
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError as rm_exc:
            logger.debug("cleanup 115 flat checkpoint tmp failed path=%s err=%s", tmp, rm_exc)


def clear_115_flat_checkpoint(account_id: int, root_fid: str, base_path: str) -> None:
    norm_base = _normalize_parent_path(base_path)
    path = _flat_checkpoint_path(account_id, str(root_fid or "0"), norm_base)
    try:
        if os.path.exists(path):
            os.unlink(path)
    except OSError as exc:
        logger.debug("clear 115 flat checkpoint skipped path=%s err=%s", path, exc)


def _preload_cached_dir_paths(
    session_factory: Callable[[], Any],
    *,
    account_id: int,
    candidate_fids: list[str],
    norm_base: str = "/",
) -> tuple[dict[str, str], dict[str, str]]:
    """B-2 修复：预加载叶子目录的同时批量回查完整祖先目录链（fid_to_path + fid_to_parent），
    防止二次扁平扫盘因纯中间目录无直属文件而缺失，进而被 upsert 误删目录行。
    """
    leaf_paths: dict[str, str] = {}
    fid_to_parent: dict[str, str] = {}
    uniq = [f for f in dict.fromkeys(candidate_fids) if f and f != "0"]
    if not uniq:
        return {}, {}

    def _ancestor_paths_for(p: str) -> list[str]:
        parts = [seg for seg in p.strip("/").split("/") if seg]
        out: list[str] = []
        acc = ""
        for seg in parts[:-1]:
            acc = f"{acc}/{seg}"
            if norm_base == "/" or acc == norm_base or acc.startswith(norm_base.rstrip("/") + "/"):
                out.append(acc)
        return out

    with session_factory() as db:
        for start in range(0, len(uniq), 300):
            chunk = uniq[start : start + 300]
            rows = db.execute(
                select(
                    DriveAccountLsdirCache.fid,
                    DriveAccountLsdirCache.parent_fid,
                    DriveAccountLsdirCache.full_path,
                    DriveAccountLsdirCache.is_dir,
                ).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.fid.in_(chunk),
                )
            ).all()
            for fval, pfval, fpath, is_d in rows:
                if bool(is_d) and str(fval or "").strip() and str(fpath or "").strip():
                    f_str = str(fval).strip()
                    leaf_paths[f_str] = _normalize_parent_path(str(fpath))
                    if str(pfval or "").strip():
                        fid_to_parent[f_str] = str(pfval).strip()

        needed_ancestors: set[str] = set()
        for lp in leaf_paths.values():
            for ap in _ancestor_paths_for(lp):
                if ap != norm_base:
                    needed_ancestors.add(ap)

        ancestor_path_to_fid: dict[str, str] = {}
        anc_list = sorted(needed_ancestors)
        for start in range(0, len(anc_list), 300):
            chunk = anc_list[start : start + 300]
            anc_rows = db.execute(
                select(
                    DriveAccountLsdirCache.fid,
                    DriveAccountLsdirCache.parent_fid,
                    DriveAccountLsdirCache.full_path,
                    DriveAccountLsdirCache.is_dir,
                ).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.full_path.in_(chunk),
                    DriveAccountLsdirCache.is_dir.is_(True),
                )
            ).all()
            for afid, apfid, afpath, _ in anc_rows:
                af_str = str(afid or "").strip()
                ap_str = _normalize_parent_path(str(afpath or ""))
                if af_str and ap_str and ap_str != "/":
                    ancestor_path_to_fid[ap_str] = af_str
                    if str(apfid or "").strip():
                        fid_to_parent[af_str] = str(apfid).strip()

    # 仅保留完整祖先链均存在的缓存目录；若任一中间祖先缺失，退回走 get_dir_path_by_cid 补齐
    resolved: dict[str, str] = {}
    for dfid, dpath in leaf_paths.items():
        anc_needed = [ap for ap in _ancestor_paths_for(dpath) if ap != norm_base]
        if all(ap in ancestor_path_to_fid for ap in anc_needed):
            resolved[dfid] = dpath
            for ap in anc_needed:
                resolved[ancestor_path_to_fid[ap]] = ap
    return resolved, fid_to_parent


def _prune_stale_rows_after_complete_flat_scan(
    session_factory: Callable[[], Any],
    *,
    account_id: int,
    norm_base: str,
    excluded_subtrees: tuple[str, ...],
    seen_file_fids: set[str],
    seen_dir_fids: set[str],
    force_empty_overwrite: bool = False,
    cliff_frozen_out: list[str] | None = None,
) -> int:
    """仅在从 offset=0 完整跑完且零错误零截断时，清理作用域内已不存在于远端的旧缓存行（严格保护 excluded_subtrees 与归零断崖目录）。"""
    import posixpath
    from app.services.lsdir_engine.cliff_guard import CLIFF_DROP_MIN_EXISTING_ITEMS

    candidate_stale: list[tuple[int, str, bool]] = []
    existing_files_by_parent: dict[str, int] = {}
    kept_files_by_parent: dict[str, int] = {}
    last_id = 0
    norm_excluded = tuple(
        _normalize_parent_path(ex)
        for ex in (excluded_subtrees or ())
        if str(ex or "").strip() and _normalize_parent_path(ex) != "/"
    )
    excluded_exact = set(norm_excluded)

    with session_factory() as db:
        while True:
            stmt = select(
                DriveAccountLsdirCache.id,
                DriveAccountLsdirCache.fid,
                DriveAccountLsdirCache.full_path,
                DriveAccountLsdirCache.is_dir,
            ).where(
                DriveAccountLsdirCache.account_id == int(account_id),
                DriveAccountLsdirCache.id > last_id,
            )
            if norm_base != "/":
                esc = _escape_like(norm_base)
                stmt = stmt.where(DriveAccountLsdirCache.full_path.like(f"{esc}/%", escape="\\"))
            stmt = stmt.order_by(DriveAccountLsdirCache.id.asc()).limit(_PRUNE_CURSOR_BATCH)
            rows = db.execute(stmt).all()
            if not rows:
                break
            for row_id, fid, full_path, is_dir in rows:
                last_id = int(row_id or 0)
                fp = _normalize_parent_path(str(full_path or ""))
                if not fp or fp == norm_base:
                    continue
                if fp in excluded_exact or is_path_excluded(fp, norm_excluded):
                    continue
                f_str = str(fid or "").strip()
                parent_dir = _normalize_parent_path(posixpath.dirname(fp) or "/")
                if bool(is_dir):
                    if f_str and f_str not in seen_dir_fids:
                        candidate_stale.append((last_id, fp, True))
                else:
                    existing_files_by_parent[parent_dir] = existing_files_by_parent.get(parent_dir, 0) + 1
                    if f_str and f_str not in seen_file_fids:
                        candidate_stale.append((last_id, parent_dir, False))
                    else:
                        kept_files_by_parent[parent_dir] = kept_files_by_parent.get(parent_dir, 0) + 1
            if len(rows) < _PRUNE_CURSOR_BATCH:
                break

        # F-M06: 115 扁平扫描局部子目录归零断崖保护（原 >= 10 个文件突变为 0 个保留文件时，冻结该目录陈旧行清理）
        frozen_parents: set[str] = set()
        if not force_empty_overwrite:
            for p_dir, exist_cnt in existing_files_by_parent.items():
                if exist_cnt >= CLIFF_DROP_MIN_EXISTING_ITEMS and kept_files_by_parent.get(p_dir, 0) == 0:
                    frozen_parents.add(p_dir)
                    logger.warning(
                        "115 flat scan cliff-drop froze stale prune account_id=%s dir=%s existing_files=%s",
                        account_id,
                        p_dir,
                        exist_cnt,
                    )
        if cliff_frozen_out is not None and frozen_parents:
            for fp in sorted(frozen_parents):
                if fp not in cliff_frozen_out:
                    cliff_frozen_out.append(fp)

        stale_ids: list[int] = []
        for row_id, scope_dir, is_dir_row in candidate_stale:
            if frozen_parents:
                if scope_dir in frozen_parents or any(
                    scope_dir.startswith(f"{fp.rstrip('/')}/") or fp.startswith(f"{scope_dir.rstrip('/')}/")
                    for fp in frozen_parents
                    if fp != "/"
                ):
                    continue
            stale_ids.append(row_id)

        deleted = 0
        for start in range(0, len(stale_ids), 500):
            chunk = stale_ids[start : start + 500]
            res = db.execute(delete(DriveAccountLsdirCache).where(DriveAccountLsdirCache.id.in_(chunk)))
            deleted += int(res.rowcount or 0)
        if deleted > 0:
            db.commit()
    return deleted


def _adapter_supports_streaming_flat(adapter: Any) -> bool:
    fn = getattr(adapter, "list_subtree_files_flat", None)
    if not callable(fn):
        return False
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError) as exc:
        logger.debug("inspect list_subtree_files_flat signature failed: %s", exc)
        return False
    params = sig.parameters
    return "on_page_items" in params and "start_offset" in params


def scan_115_flat_subtree(
    adapter: Any,
    *,
    account_id: int,
    root_fid: str,
    base_path: str,
    excluded_subtrees: tuple[str, ...] = (),
    max_pages: int = _DEFAULT_MAX_PAGES,
    max_dir_lookups: int = _DEFAULT_MAX_DIR_LOOKUPS,
    cancel_event: threading.Event | None = None,
    progress_hook: Callable[[dict[str, Any]], None] | None = None,
    session_factory: Callable[[], Any] | None = None,
    resume_checkpoint: bool = True,
    force_empty_overwrite: bool = False,
) -> dict[str, Any]:
    """执行 115 PB 级流式扁平拉取全量建库；支持页级断点续扫，任何截断/风控均 Fail-Closed 返回 `fallback_subtrees=[base_path]`。"""
    norm_base = _normalize_parent_path(base_path)
    norm_root_fid = str(root_fid or "0").strip() or "0"
    sf = session_factory or SessionLocal
    result: dict[str, Any] = {
        "ok": False,
        "scanned_dirs": 0,
        "cached_items": 0,
        "flat_files": 0,
        "flat_pages": 0,
        "dir_lookups": 0,
        "pruned_stale": 0,
        "resumed_offset": 0,
        "fallback_subtrees": [],
        "cliff_frozen_paths": [],
        "paused": False,
        "error": "",
    }
    if not hasattr(adapter, "list_subtree_files_flat") or not hasattr(adapter, "get_dir_path_by_cid"):
        result["error"] = "adapter_missing_flat_scan"
        result["fallback_subtrees"] = [norm_base]
        return result

    def _is_cancelled() -> bool:
        return bool(cancel_event is not None and cancel_event.is_set())

    def _emit_progress(
        current_path: str,
        pending: int,
        *,
        scanned_dirs: int | None = None,
        cached_items: int | None = None,
    ) -> None:
        if progress_hook is None:
            return
        from types import SimpleNamespace

        eff_scanned = int(result["scanned_dirs"] if scanned_dirs is None else scanned_dirs)
        eff_cached = int(result["cached_items"] if cached_items is None else cached_items)
        eff_pending = max(0, int(pending))
        payload = {
            "scanned_dirs": eff_scanned,
            "cached_items": eff_cached,
            "pending_dirs": eff_pending,
            "current_path": current_path,
        }
        try:
            progress_hook(payload)
        except TypeError:
            try:
                stats_ns = SimpleNamespace(scanned_dirs=eff_scanned, cached_items=eff_cached)
                progress_hook(stats_ns, current_path, eff_pending)  # type: ignore[misc]
            except Exception as exc2:
                logger.debug("115 flat scan 3-arg progress_hook skipped: %s", exc2)
        except Exception as exc:
            logger.debug("115 flat scan progress_hook skipped: %s", exc)

    if _is_cancelled():
        result["paused"] = True
        return result

    base_prefix = "/" if norm_base == "/" else f"{norm_base}/"
    norm_excluded = tuple(
        _normalize_parent_path(ex)
        for ex in (excluded_subtrees or ())
        if str(ex or "").strip() and _normalize_parent_path(ex) != "/"
    )
    excluded_exact_set = set(norm_excluded)

    def _in_base(p: str) -> bool:
        return True if norm_base == "/" else (p == norm_base or p.startswith(base_prefix))

    def _in_scope(p: str) -> bool:
        return _in_base(p) and not is_path_excluded(p, norm_excluded)

    fid_to_path: dict[str, str] = {"0": "/", norm_root_fid: norm_base}
    fid_to_parent: dict[str, str] = {}
    persisted_dir_fids: set[str] = set()
    seen_file_fids: set[str] = set()
    seen_dir_fids: set[str] = {norm_root_fid}
    abort_reason: list[str] = []

    def _resolve_and_persist_chunk(
        chunk_files: list[dict[str, Any]],
        *,
        prune_missing: bool,
        allow_when_paused: bool = False,
    ) -> bool:
        if not chunk_files:
            return True
        chunk_pfids = list(
            dict.fromkeys(
                str(it.get("parent_fid") or norm_root_fid).strip() or norm_root_fid
                for it in chunk_files
                if isinstance(it, dict)
            )
        )
        unseen_pfids = [f for f in chunk_pfids if f not in fid_to_path]
        if unseen_pfids:
            pre_paths, pre_parents = _preload_cached_dir_paths(
                sf,
                account_id=int(account_id),
                candidate_fids=unseen_pfids,
                norm_base=norm_base,
            )
            fid_to_path.update(pre_paths)
            fid_to_parent.update(pre_parents)

        missing_pfids = [f for f in unseen_pfids if f not in fid_to_path]
        # M-18 / P1-R9: 任何暂停/取消态下均不再发出新的目录反查 HTTP 请求，保留上一批安全断点
        if _is_cancelled():
            result["paused"] = True
            return False
        for idx, pfid in enumerate(missing_pfids):
            if _is_cancelled():
                result["paused"] = True
                return False
            if pfid in fid_to_path:
                continue
            if result["dir_lookups"] >= max(1, int(max_dir_lookups)):
                abort_reason.append(f"115 目录反查超过上限({max_dir_lookups})，安全回退标准 BFS")
                return False
            result["dir_lookups"] += 1
            try:
                info = adapter.get_dir_path_by_cid(pfid, cancel_event=cancel_event)
            except TypeError:
                info = adapter.get_dir_path_by_cid(pfid)
            if not isinstance(info, dict) or not info.get("path"):
                abort_reason.append(f"反查目录路径失败 cid={pfid}")
                return False
            resolved_p = _normalize_parent_path(str(info["path"]))
            if _is_risk_control_path(resolved_p):
                abort_reason.append("检测到 115 风控目录 (**)，中止扁平落库并安全回退")
                return False
            ancestors = list(info.get("ancestors") or [])
            prev_cid = "0"
            for anc_cid_raw, anc_path_raw in ancestors:
                ac = str(anc_cid_raw or "").strip()
                ap = _normalize_parent_path(str(anc_path_raw or "/"))
                if not ac:
                    continue
                fid_to_path[ac] = ap
                if ac != "0":
                    fid_to_parent[ac] = prev_cid
                prev_cid = ac
            fid_to_path[pfid] = resolved_p
            if idx == 0 or idx % 10 == 0 or idx + 1 == len(missing_pfids):
                _emit_progress(
                    f"{resolved_p} (反查目录 {idx + 1}/{len(missing_pfids)})",
                    max(0, len(missing_pfids) - idx - 1),
                )

        dir_children: dict[str, dict[str, dict[str, Any]]] = {}
        path_to_fid: dict[str, str] = {norm_base: norm_root_fid}

        # 仅将本批涉及到的作用域目录链纳入父子组装，避免重复写全量祖先
        involved_fids: set[str] = set()
        for pfid in chunk_pfids:
            cur = pfid
            depth_guard = 0
            while cur and cur != "0" and depth_guard < 64:
                depth_guard += 1
                if cur in involved_fids:
                    break
                dpath = fid_to_path.get(cur)
                if not dpath:
                    break
                involved_fids.add(cur)
                if cur == norm_root_fid or dpath == norm_base:
                    break
                cur = fid_to_parent.get(cur) or ""

        if prune_missing and excluded_exact_set:
            for efid, epath in fid_to_path.items():
                if epath in excluded_exact_set and _in_base(epath):
                    involved_fids.add(efid)

        for dfid in involved_fids:
            dpath = fid_to_path.get(dfid)
            if not dpath or dfid == "0":
                continue
            if _in_scope(dpath):
                path_to_fid[dpath] = dfid
                seen_dir_fids.add(dfid)
                dir_children.setdefault(dfid, {})

        for dfid in involved_fids:
            dpath = fid_to_path.get(dfid)
            if not dpath or dfid in (norm_root_fid, "0") or dpath == norm_base:
                continue
            is_excluded_root = dpath in excluded_exact_set and _in_base(dpath)
            if not (_in_scope(dpath) or is_excluded_root):
                continue
            parent_p = "/" if "/" not in dpath.lstrip("/") else dpath.rsplit("/", 1)[0]
            parent_fid_val = fid_to_parent.get(dfid) or path_to_fid.get(parent_p)
            if not parent_fid_val or not _in_scope(parent_p):
                continue
            dir_name = dpath.rsplit("/", 1)[-1]
            dir_children.setdefault(parent_fid_val, {})[f"d:{dfid}"] = {
                "fid": dfid,
                "file_name": dir_name,
                "file_type": 0,
                "dir": True,
                "size": 0,
            }

        for item in chunk_files:
            if not isinstance(item, dict):
                continue
            pfid = str(item.get("parent_fid") or norm_root_fid).strip() or norm_root_fid
            ppath = fid_to_path.get(pfid)
            if not ppath or not _in_scope(ppath):
                continue
            fname = str(item.get("file_name") or item.get("name") or "").strip()
            cfid = str(item.get("fid") or "").strip()
            if not fname or not cfid:
                continue
            seen_file_fids.add(cfid)
            dir_children.setdefault(pfid, {})[f"f:{cfid}"] = item

        ordered_fids = sorted(
            [f for f in dir_children.keys() if f in fid_to_path and _in_scope(fid_to_path[f]) and (dir_children[f] or prune_missing)],
            key=lambda f: (fid_to_path[f].count("/"), fid_to_path[f]),
        )
        for start in range(0, len(ordered_fids), _BATCH_DIRS_PER_TX):
            if not allow_when_paused and _is_cancelled():
                result["paused"] = True
                return False
            sub_fids = ordered_fids[start : start + _BATCH_DIRS_PER_TX]
            # M-18: SQLite 锁竞争重试（最多 3 次退避），避免单次 database is locked 整轮回退标准 BFS
            max_lock_retries = 3
            for tx_attempt in range(max_lock_retries + 1):
                with sf() as db:
                    try:
                        batch_dirs_added = 0
                        batch_items_added = 0
                        newly_persisted: list[str] = []
                        for dfid in sub_fids:
                            dpath = fid_to_path[dfid]
                            items_list = list(dir_children[dfid].values())
                            upserted = upsert_drive_account_lsdir_items(
                                db,
                                account_id=int(account_id),
                                drive_type="115",
                                parent_fid=dfid,
                                parent_path=dpath,
                                items=items_list,
                                prune_missing=prune_missing,
                            )
                            if dfid not in persisted_dir_fids:
                                newly_persisted.append(dfid)
                                batch_dirs_added += 1
                            elif prune_missing:
                                batch_dirs_added += 1
                            batch_items_added += len(upserted)
                        db.commit()
                        persisted_dir_fids.update(newly_persisted)
                        result["scanned_dirs"] += batch_dirs_added
                        result["cached_items"] += batch_items_added
                        break
                    except OperationalError as lock_exc:
                        db.rollback()
                        low_msg = str(lock_exc or "").lower()
                        is_lock_err = any(tok in low_msg for tok in ("locked", "busy", "lock wait timeout", "deadlock"))
                        if is_lock_err and tx_attempt < max_lock_retries and (allow_when_paused or not _is_cancelled()):
                            time.sleep(0.15 * (tx_attempt + 1))
                            continue
                        logger.warning("115 flat scan batch persist lock failed account_id=%s err=%s", account_id, lock_exc)
                        abort_reason.append(f"扁平落库锁失败: {lock_exc}")
                        return False
                    except Exception as exc:
                        db.rollback()
                        logger.warning("115 flat scan batch persist failed account_id=%s err=%s", account_id, exc)
                        abort_reason.append(f"扁平落库失败: {exc}")
                        return False
        return True

    use_streaming = _adapter_supports_streaming_flat(adapter)
    start_offset = 0
    if use_streaming and resume_checkpoint:
        cp = load_115_flat_checkpoint(int(account_id), norm_root_fid, norm_base)
        if cp and int(cp.get("next_offset") or 0) > 0:
            start_offset = int(cp["next_offset"])
            result["resumed_offset"] = start_offset
            logger.info("115 流式扁平建库从页断点续扫 account_id=%s base=%s start_offset=%s", account_id, norm_base, start_offset)

    _emit_progress(
        f"{norm_base} (115 流式扁平极速拉取中{' · 续扫' if start_offset > 0 else ''})",
        1,
        scanned_dirs=0,
        cached_items=0,
    )

    if use_streaming:
        stream_buf: list[dict[str, Any]] = []
        last_ckpt_offset = start_offset
        last_pages_done = 0
        last_total_count = 0

        def _flush_stream_buf(
            next_offset: int,
            pages_done: int,
            total_cnt: int,
            *,
            allow_when_paused: bool = False,
        ) -> bool:
            nonlocal last_ckpt_offset, last_pages_done, last_total_count
            if not stream_buf:
                return True
            to_write = list(stream_buf)
            ok = _resolve_and_persist_chunk(to_write, prune_missing=False, allow_when_paused=allow_when_paused)
            if not ok:
                return False
            stream_buf.clear()
            last_ckpt_offset = next_offset
            last_pages_done = pages_done
            last_total_count = total_cnt
            _save_115_flat_checkpoint(
                int(account_id),
                norm_root_fid,
                norm_base,
                next_offset=next_offset,
                pages_done=pages_done,
                flat_files=result["flat_files"],
                total_count=total_cnt,
            )
            return True

        def _on_page_items(pages_no: int, page_items: list[dict[str, Any]], next_offset: int, total_cnt: int) -> bool:
            nonlocal last_ckpt_offset, last_pages_done, last_total_count
            result["flat_pages"] = int(pages_no)
            result["flat_files"] += len(page_items)
            stream_buf.extend(page_items)
            last_pages_done = int(pages_no)
            last_total_count = int(total_cnt or 0)
            est_left = max(1, (total_cnt - next_offset + 1149) // 1150) if total_cnt > next_offset else 1
            suffix = f"/{total_cnt}" if total_cnt > 0 else ""
            if len(stream_buf) >= _STREAM_FLUSH_FILES:
                ok_flush = _flush_stream_buf(next_offset, pages_no, total_cnt)
                if not ok_flush:
                    return False
                _emit_progress(
                    f"{norm_base} (115 流式扁平第 {pages_no} 页 · 已落库 {next_offset}{suffix} 文件)",
                    est_left,
                    cached_items=max(result["cached_items"], result["flat_files"]),
                )
                return not _is_cancelled()
            _emit_progress(
                f"{norm_base} (115 流式扁平第 {pages_no} 页 · 已拉取 {next_offset}{suffix} 文件)",
                est_left,
                cached_items=max(result["cached_items"], result["flat_files"]),
            )
            return not _is_cancelled()

        flat_res = adapter.list_subtree_files_flat(
            norm_root_fid,
            max_pages=max_pages,
            start_offset=start_offset,
            on_page_items=_on_page_items,
            cancel_event=cancel_event,
        )
        flat_meta = flat_res.get("data") if isinstance(flat_res, dict) and isinstance(flat_res.get("data"), dict) else {}
        res_paused = bool(
            result["paused"]
            or (isinstance(flat_res, dict) and (bool(flat_res.get("paused")) or bool(flat_meta.get("paused"))))
        )
        res_next_offset = int(
            (flat_res or {}).get("next_offset")
            or flat_meta.get("next_offset")
            or (start_offset + int(result["flat_files"]))
            or last_ckpt_offset
        )
        res_pages = int((flat_res or {}).get("pages") or flat_meta.get("pages") or last_pages_done)
        res_total = int((flat_res or {}).get("total_count") or flat_meta.get("total_count") or last_total_count)
        if res_paused or _is_cancelled():
            # P1-R9 (M-18): 暂停/取消后绝不重入 _flush_stream_buf 触发不可取消的目录反查，直接退出保留上一批安全断点
            result["paused"] = True
            return result
        if abort_reason:
            clear_115_flat_checkpoint(int(account_id), norm_root_fid, norm_base)
            result["error"] = abort_reason[0]
            result["fallback_subtrees"] = [norm_base]
            return result
        if not isinstance(flat_res, dict) or int(flat_res.get("code", 1)) != 0:
            clear_115_flat_checkpoint(int(account_id), norm_root_fid, norm_base)
            result["error"] = str((flat_res or {}).get("message") or "115 扁平拉取失败")
            result["fallback_subtrees"] = [norm_base]
            return result
        if bool(flat_res.get("truncated")):
            clear_115_flat_checkpoint(int(account_id), norm_root_fid, norm_base)
            result["error"] = f"115 扁平拉取触及页数上限({max_pages})，安全回退标准 BFS"
            result["fallback_subtrees"] = [norm_base]
            return result

        # 落盘尾批
        if stream_buf:
            ok_tail = _flush_stream_buf(
                int(flat_res.get("next_offset") or last_ckpt_offset),
                int(flat_res.get("pages") or last_pages_done),
                int(flat_res.get("total_count") or last_total_count),
            )
            if result["paused"]:
                return result
            if not ok_tail:
                clear_115_flat_checkpoint(int(account_id), norm_root_fid, norm_base)
                result["error"] = abort_reason[0] if abort_reason else "扁平尾批落库失败"
                result["fallback_subtrees"] = [norm_base]
                return result

        if result["flat_files"] == 0 and start_offset == 0:
            clear_115_flat_checkpoint(int(account_id), norm_root_fid, norm_base)
            result["error"] = "flat_empty_verify_via_bfs"
            result["fallback_subtrees"] = [norm_base]
            return result

        # 仅在从 offset=0 完整跑完且零异常时执行作用域陈旧行清理
        if start_offset == 0 and seen_file_fids:
            try:
                result["pruned_stale"] = _prune_stale_rows_after_complete_flat_scan(
                    sf,
                    account_id=int(account_id),
                    norm_base=norm_base,
                    excluded_subtrees=norm_excluded,
                    seen_file_fids=seen_file_fids,
                    seen_dir_fids=seen_dir_fids,
                    force_empty_overwrite=bool(force_empty_overwrite),
                    cliff_frozen_out=result.setdefault("cliff_frozen_paths", []),
                )
            except Exception as prune_exc:
                logger.warning("115 flat scan stale prune skipped account_id=%s err=%s", account_id, prune_exc)
        clear_115_flat_checkpoint(int(account_id), norm_root_fid, norm_base)
    else:
        # 兼容精简/单测自定义适配器（未实现 on_page_items 参数）
        def _on_flat_page(pages: int, fetched: int, total_cnt: int) -> None:
            est_left_pages = max(1, (total_cnt - fetched + 1149) // 1150) if total_cnt > fetched else 1
            suffix = f"/{total_cnt}" if total_cnt > 0 else ""
            _emit_progress(
                f"{norm_base} (115 扁平第 {pages} 页 · 已拉取 {fetched}{suffix} 文件)",
                est_left_pages,
                scanned_dirs=pages,
                cached_items=fetched,
            )

        try:
            flat_res = adapter.list_subtree_files_flat(
                norm_root_fid,
                max_pages=max_pages,
                on_page_progress=_on_flat_page,
                cancel_event=cancel_event,
            )
        except TypeError:
            flat_res = adapter.list_subtree_files_flat(norm_root_fid, max_pages=max_pages)
        if isinstance(flat_res, dict) and bool(flat_res.get("paused")):
            result["paused"] = True
            return result
        if not isinstance(flat_res, dict) or int(flat_res.get("code", 1)) != 0:
            result["error"] = str((flat_res or {}).get("message") or "115 扁平拉取失败")
            result["fallback_subtrees"] = [norm_base]
            return result
        if bool(flat_res.get("truncated")):
            result["error"] = f"115 扁平拉取触及页数上限({max_pages})，安全回退标准 BFS"
            result["fallback_subtrees"] = [norm_base]
            return result

        raw_files = list(((flat_res.get("data") or {}).get("list")) or [])
        result["flat_files"] = len(raw_files)
        result["flat_pages"] = int(flat_res.get("pages") or 0)
        if not raw_files:
            result["error"] = "flat_empty_verify_via_bfs"
            result["fallback_subtrees"] = [norm_base]
            return result

        # 一次性全量解析落库（支持 prune_missing=True 对齐旧单测契约）
        ok_all = _resolve_and_persist_chunk(raw_files, prune_missing=True)
        if result["paused"]:
            return result
        if not ok_all:
            result["error"] = abort_reason[0] if abort_reason else "扁平落库失败"
            result["fallback_subtrees"] = [norm_base]
            return result

    result["ok"] = True
    logger.info(
        "115 扁平极速建库完成 account_id=%s base=%s pages=%s files=%s dirs=%s lookups=%s pruned=%s resumed_offset=%s",
        account_id,
        norm_base,
        result["flat_pages"],
        result["flat_files"],
        result["scanned_dirs"],
        result["dir_lookups"],
        result["pruned_stale"],
        result["resumed_offset"],
    )
    return result
