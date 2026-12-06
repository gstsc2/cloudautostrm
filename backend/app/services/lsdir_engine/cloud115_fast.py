"""v2.49.0: 115 网盘扁平拉取全量极速建库引擎（`show_dir=0 & cur=0` + 祖先面包屑目录树拼接）。

核心原理（对标 p115client::fs_files + P115StrmHelper 极速首扫）：
1. 调用 `adapter.list_subtree_files_flat(root_fid)` 跨全部子目录批量拉取文件（Web 每页 1,150 条 / OpenAPI 每页 200 条），
   深层多目录影视库可把数万次 `ls_dir` 压缩为几十次请求（提速 10×–100×）；
2. 提取文件涉及的唯一 `parent_fid` 集合：
   - 优先批量从本地 `DriveAccountLsdirCache` 命中已有目录路径；
   - 对未命中的 `parent_fid`，调用轻量 `adapter.get_dir_path_by_cid(pfid)` 并将响应 `path` 面包屑里的全部祖先一次性缓存，
     大幅折叠重复目录反查；
3. 按深度从浅到深组装 `(parent_fid, parent_path, [child_dirs..., child_files...])` 并以小事务（12 目录/批）落库，
   保持 `DriveAccountLsdirCache` 的 `(account_id, fid)`、`pick_code`、`content_hash` 与逐目录 BFS 100% 同构；
4. Fail-Closed 护栏：扁平拉取超页截断、接口报错、目录反查超预算或遇到 115 `**` 风控目录时，
   立即放弃写入残缺快照并返回 `fallback_subtrees=[base_path]`，无缝交回标准 BFS 逐层兜底。
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Callable

from sqlalchemy import select

from app.db.session import SessionLocal
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services.drive_account_lsdir_cache import (
    _normalize_parent_path,
    is_path_excluded,
    upsert_drive_account_lsdir_items,
)

logger = logging.getLogger(__name__)

_DEFAULT_MAX_PAGES = 150
_DEFAULT_MAX_DIR_LOOKUPS = 3000
_BATCH_DIRS_PER_TX = 12


def _is_risk_control_path(path: str) -> bool:
    for seg in str(path or "").split("/"):
        s = seg.strip()
        if s == "**" or s.startswith("**"):
            return True
    return False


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
) -> dict[str, Any]:
    """执行 115 扁平拉取全量建库；任何截断/异常均 Fail-Closed 返回 `fallback_subtrees=[base_path]`。"""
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
        "fallback_subtrees": [],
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

    _emit_progress(f"{norm_base} (115 扁平极速拉取中)", 1, scanned_dirs=0, cached_items=0)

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
        # 可能是空目录或仅含空子目录：交回标准 BFS 核验（1 次 ls_dir 即可）
        result["error"] = "flat_empty_verify_via_bfs"
        result["fallback_subtrees"] = [norm_base]
        return result

    # 1. 收集所有唯一父目录 fid 并用本地缓存预热
    unique_pfids = list(
        dict.fromkeys(
            str(it.get("parent_fid") or norm_root_fid).strip() or norm_root_fid
            for it in raw_files
            if isinstance(it, dict)
        )
    )
    fid_to_path: dict[str, str] = {"0": "/", norm_root_fid: norm_base}
    preloaded_paths, preloaded_parents = _preload_cached_dir_paths(
        sf,
        account_id=int(account_id),
        candidate_fids=unique_pfids,
        norm_base=norm_base,
    )
    fid_to_path.update(preloaded_paths)
    fid_to_parent: dict[str, str] = dict(preloaded_parents)

    # 2. 对未缓存的 parent_fid 批量反查完整祖先面包屑
    missing_pfids = [f for f in unique_pfids if f not in fid_to_path]
    for idx, pfid in enumerate(missing_pfids):
        if _is_cancelled():
            result["paused"] = True
            return result
        if pfid in fid_to_path:
            continue
        if result["dir_lookups"] >= max(1, int(max_dir_lookups)):
            result["error"] = f"115 目录反查超过上限({max_dir_lookups})，安全回退标准 BFS"
            result["fallback_subtrees"] = [norm_base]
            return result
        result["dir_lookups"] += 1
        info = adapter.get_dir_path_by_cid(pfid)
        if not isinstance(info, dict) or not info.get("path"):
            # 反查失败时 Fail-Closed 回退 BFS，绝不丢失目录树
            result["error"] = f"反查目录路径失败 cid={pfid}"
            result["fallback_subtrees"] = [norm_base]
            return result
        resolved_p = _normalize_parent_path(str(info["path"]))
        if _is_risk_control_path(resolved_p):
            result["error"] = "检测到 115 风控目录 (**)，中止扁平落库并安全回退"
            result["fallback_subtrees"] = [norm_base]
            return result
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
                scanned_dirs=idx + 1,
                cached_items=len(raw_files),
            )

    # 3. 过滤归属 base_path 内、非排除子树的路径，并按父目录组装完整子目录 + 文件分组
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

    # (parent_fid, parent_path) -> dict[child_key -> item_dict]
    dir_children: dict[str, dict[str, dict[str, Any]]] = {norm_root_fid: {}}
    path_to_fid: dict[str, str] = {norm_base: norm_root_fid}

    # 先将所有已解析在作用域内的祖先目录链注册到父目录组里
    for dfid, dpath in list(fid_to_path.items()):
        if dfid == "0" or not _in_scope(dpath):
            continue
        path_to_fid[dpath] = dfid
        dir_children.setdefault(dfid, {})

    for dfid, dpath in list(fid_to_path.items()):
        if dfid == norm_root_fid or dfid == "0" or dpath == norm_base:
            continue
        # v2.50.0 (B-04): 精确命中 excluded_subtrees 的目录根保留在父目录组中（防父目录 upsert 回收抹除静态子树缓存），
        # 但绝不为其创建 dir_children[dfid] 落库组。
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

    # 再将扁平文件挂到各自 parent_fid 下
    for item in raw_files:
        if not isinstance(item, dict):
            continue
        pfid = str(item.get("parent_fid") or norm_root_fid).strip() or norm_root_fid
        ppath = fid_to_path.get(pfid)
        if not ppath or not _in_scope(ppath):
            continue
        fname = str(item.get("file_name") or "").strip()
        cfid = str(item.get("fid") or "").strip()
        if not fname or not cfid:
            continue
        dir_children.setdefault(pfid, {})[f"f:{cfid}"] = item

    # 4. 按目录深度从浅到深小事务分批落库
    ordered_fids = sorted(
        [f for f in dir_children.keys() if f in fid_to_path and _in_scope(fid_to_path[f])],
        key=lambda f: (fid_to_path[f].count("/"), fid_to_path[f]),
    )
    total_dirs = len(ordered_fids)
    for start in range(0, total_dirs, _BATCH_DIRS_PER_TX):
        if _is_cancelled():
            result["paused"] = True
            return result
        chunk = ordered_fids[start : start + _BATCH_DIRS_PER_TX]
        with sf() as db:
            try:
                for dfid in chunk:
                    dpath = fid_to_path[dfid]
                    items_list = list(dir_children[dfid].values())
                    upserted = upsert_drive_account_lsdir_items(
                        db,
                        account_id=int(account_id),
                        drive_type="115",
                        parent_fid=dfid,
                        parent_path=dpath,
                        items=items_list,
                    )
                    result["scanned_dirs"] += 1
                    result["cached_items"] += len(upserted)
                db.commit()
            except Exception as exc:
                db.rollback()
                logger.warning("115 flat scan batch persist failed account_id=%s err=%s", account_id, exc)
                result["error"] = f"扁平落库失败: {exc}"
                result["fallback_subtrees"] = [norm_base]
                return result
        _emit_progress(fid_to_path[chunk[-1]], max(0, total_dirs - (start + len(chunk))))

    result["ok"] = True
    logger.info(
        "115 扁平极速建库完成 account_id=%s base=%s pages=%s files=%s dirs=%s lookups=%s",
        account_id,
        norm_base,
        result["flat_pages"],
        result["flat_files"],
        result["scanned_dirs"],
        result["dir_lookups"],
    )
    return result
