"""v2.48.0: 分网盘自适应监控扫描执行器（115 生活事件 / 目录 mtime 剪枝 / 阿里 OpenAPI 快检 / 百度 listall / 本地增量）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import logging
import os
from pathlib import Path
import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.drive_content import content_digest
from app.core.path_utils import is_media_staging_name
from app.extensions.runtime.drama_executor import get_fid, get_name, get_updated_at, is_dir
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.monitor_file_record import MonitorFileRecord
from app.models.monitor_source import MonitorSource
from app.services.monitor_organize.execution_boundary import settle_threshold
from app.services.lsdir_engine.delta_115 import (
    LIFE_MUTATION_BEHAVIOR_TYPES,
    compute_405_failover_state,
    resolve_preferred_life_channel,
)
from app.services.monitor_organize.strategies import (
    load_source_strategy_state,
    needs_full_reconcile,
    save_source_strategy_state,
)

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class StrategyScanResult:
    files: list[Any] = field(default_factory=list)
    dirs_scanned: int = 0
    errors: list[str] = field(default_factory=list)
    strategy_used: str = "full_poll"
    strategy_detail: str = ""
    pruned_dirs: int = 0
    fast_skipped: bool = False
    partial: bool = False
    # partial=True 时，哪些 rel_dir 前缀下的历史记录应保留而不被驱逐（None 表示保留所有未命中目录）
    pruned_rel_prefixes: set[str] = field(default_factory=set)
    # 局部定向扫描时（如 115 命中单目录 / local_watch 脏目录），仅允许驱逐这些 rel_dir 下消失的文件
    scoped_evict_rel_dirs: set[str] | None = None
    next_state_patch: dict[str, Any] = field(default_factory=dict)


def _norm_posix(raw: str | None) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    if not text or text == "/":
        return "/"
    parts = [p for p in text.split("/") if p and p != "."]
    return "/" + "/".join(parts)


def _rel_matches_prefix(rel_dir: str, prefixes: set[str]) -> bool:
    if not prefixes:
        return False
    norm = str(rel_dir or "").strip("/")
    for p in prefixes:
        pn = str(p or "").strip("/")
        if not pn:
            return True
        if norm == pn or norm.startswith(pn + "/"):
            return True
    return False


def _unsettled_parent_rels(source: MonitorSource, existing: dict[str, MonitorFileRecord]) -> set[str]:
    req_settle = settle_threshold(source)
    if req_settle <= 0:
        return set()
    rels: set[str] = set()
    for rec in existing.values():
        if str(rec.status or "").strip().lower() == "applied":
            continue
        if int(getattr(rec, "stable_scans", 0) or 0) < req_settle:
            rels.add(str(rec.parent_rel or "").strip("/"))
    return rels


def _resolve_drive_account(db: Session, account_name: str | None) -> DriveAccount | None:
    name = str(account_name or "").strip()
    if not name:
        return None
    return db.execute(select(DriveAccount).where(DriveAccount.name == name)).scalars().first()


def walk_videos_with_mtime_prune(
    adapter: Any,
    root_fid: str,
    *,
    recursive: bool,
    exts: tuple[str, ...],
    exclude_keywords: tuple[str, ...],
    offline_mode: bool,
    max_dirs: int,
    max_files: int,
    enable_prune: bool,
    prev_dir_mtimes: dict[str, str],
    unsettled_rels: set[str],
    list_children_fn: Any,
    is_video_name_fn: Any,
    is_offline_bt_junk_fn: Any,
    get_size_fn: Any,
    join_rel_fn: Any,
    scanned_file_cls: Any,
    bluray_dirs: frozenset[str],
    offline_ignore_dirs: frozenset[str],
    prev_leaf_dirs: set[str] | None = None,
    next_leaf_dirs_out: set[str] | None = None,
) -> tuple[list[Any], int, list[str], int, set[str], dict[str, str], dict[str, str]]:
    """支持叶子目录专用 mtime 剪枝与 fid->rel 索引采集的统一网盘 BFS 遍历（v2.50.0 B-09：绝不剪枝含子目录的中间节点）。"""
    files: list[Any] = []
    errors: list[str] = []
    queue: list[tuple[str, str]] = [("", str(root_fid))]
    dirs_scanned = 0
    pruned_dirs = 0
    pruned_prefixes: set[str] = set()
    next_dir_mtimes: dict[str, str] = {}
    dir_fid_to_rel: dict[str, str] = {str(root_fid): ""}
    known_leaves: set[str] = set(prev_leaf_dirs or ())

    while queue and dirs_scanned < max_dirs:
        rel_dir, dir_fid = queue.pop(0)
        dirs_scanned += 1
        try:
            children = list_children_fn(adapter, dir_fid)
        except Exception as exc:
            message = f"ls_dir 失败 dir={rel_dir or '/'} fid={dir_fid}: {exc}"
            logger.warning(message)
            errors.append(message)
            continue

        child_dir_names = {get_name(c).strip().lower() for c in children if is_dir(c) and get_name(c).strip()}
        if child_dir_names & {"bdmv", "video_ts"}:
            logger.info("检测到蓝光/DVD 原盘结构目录（BDMV/VIDEO_TS），整棵跳过防拆毁 dir=%s", rel_dir or "/")
            continue
        child_file_names = {get_name(c).strip().lower() for c in children if not is_dir(c) and get_name(c).strip()}
        if child_file_names & {".ignore", ".nomedia"}:
            logger.info("检测到跳过标记文件（.ignore/.nomedia），整棵目录跳过 dir=%s", rel_dir or "/")
            continue
        # B-09: 精确标记当前扫描过的目录是否为无子目录的叶子目录
        if next_leaf_dirs_out is not None and rel_dir and not child_dir_names:
            next_leaf_dirs_out.add(rel_dir)

        for item in children:
            name = get_name(item).strip()
            if not name:
                continue
            if is_dir(item):
                if not recursive:
                    continue
                if name.lower() in bluray_dirs:
                    continue
                if offline_mode and name.lower() in offline_ignore_dirs:
                    continue
                child_fid = str(get_fid(item) or "").strip()
                if not child_fid:
                    continue
                child_rel = join_rel_fn(rel_dir, name)
                child_mtime = str(get_updated_at(item) or "").strip()
                dir_fid_to_rel[child_fid] = child_rel
                if child_mtime:
                    next_dir_mtimes[child_rel] = child_mtime

                # v2.50.0 (B-09): 仅允许剪枝上一轮已确认无子目录的叶子目录（child_rel in known_leaves）
                if (
                    enable_prune
                    and child_rel in known_leaves
                    and child_mtime
                    and prev_dir_mtimes.get(child_rel) == child_mtime
                    and not any(ur == child_rel or ur.startswith(child_rel + "/") for ur in unsettled_rels)
                ):
                    pruned_dirs += 1
                    pruned_prefixes.add(child_rel)
                    if next_leaf_dirs_out is not None:
                        next_leaf_dirs_out.add(child_rel)
                    continue
                queue.append((child_rel, child_fid))
                continue

            if not is_video_name_fn(name, exts):
                continue
            if exclude_keywords and any(word in name.lower() for word in exclude_keywords):
                continue
            if offline_mode and is_offline_bt_junk_fn(name, rel_dir):
                continue
            size = get_size_fn(item)
            if offline_mode and size <= 0:
                continue
            fid = str(get_fid(item) or "").strip()
            if not fid:
                continue
            files.append(
                scanned_file_cls(
                    fid=fid,
                    name=name,
                    rel_path=join_rel_fn(rel_dir, name),
                    parent_rel=rel_dir,
                    size=size,
                    updated_at=str(get_updated_at(item) or ""), content_hash=content_digest(item),
                )
            )
            if len(files) >= max_files:
                errors.append(f"文件数量超过上限 {max_files}，本次扫描提前结束")
                return files, dirs_scanned, errors, pruned_dirs, pruned_prefixes, next_dir_mtimes, dir_fid_to_rel

    if queue and dirs_scanned >= max_dirs:
        errors.append(f"目录数量超过上限 {max_dirs}，本次扫描提前结束")

    return files, dirs_scanned, errors, pruned_dirs, pruned_prefixes, next_dir_mtimes, dir_fid_to_rel


def _life_targets(db, source, adapter, account, root_fid, known_fid_to_rel, candidates, unsettled, existing):
    """Resolve events and settle checks against the same directory scope."""
    root = _norm_posix(source.dir_path)
    outside_fids: set[str] = set()
    outside_rels: set[str] = set()

    def remember(fstr, path):
        path = _norm_posix(path)
        if path == root or path.startswith(root.rstrip("/") + "/"):
            if fstr not in outside_fids:
                known_fid_to_rel[fstr] = path[len(root):].strip("/")
        else:
            outside_fids.add(fstr)
            old_rel = known_fid_to_rel.pop(fstr, None)
            if old_rel is not None:
                outside_rels.add(old_rel)

    # Include settle-only parents even when no new event mentions them.
    ids = dict.fromkeys(candidates)
    if unsettled:
        ids.update((fid, None) for fid, rel in known_fid_to_rel.items() if rel in unsettled)
    if account is not None:
        cache = DriveAccountLsdirCache
        keys = list(ids)
        for start in range(0, len(keys), 200):
            rows = db.execute(select(cache.fid, cache.full_path).where(
                cache.account_id == account.id, cache.is_dir.is_(True), cache.fid.in_(keys[start:start + 200]),
            ))
            for fid, path in rows:
                remember(str(fid).strip(), path)

    # A moved parent invalidates descendants and records retained by partial scans.
    evicted = set()
    if outside_rels:
        evicted = {rec.parent_rel for rec in existing.values() if _rel_matches_prefix(rec.parent_rel, outside_rels)}
        for fid, rel in list(known_fid_to_rel.items()):
            if _rel_matches_prefix(rel, outside_rels):
                outside_fids.add(fid)
                known_fid_to_rel.pop(fid)

    hit_targets = {}
    budget = 15
    for cfid in ids:
        if cfid in outside_fids:
            continue
        if cfid not in known_fid_to_rel:
            if not budget or not hasattr(adapter, "get_dir_path_by_cid"):
                return None, evicted
            budget -= 1
            info = adapter.get_dir_path_by_cid(cfid)
            if not isinstance(info, dict) or not info.get("path"):
                return None, evicted
            remember(cfid, info["path"])
            if cfid in outside_fids:
                continue
        if source.recursive:
            hit_targets[cfid] = known_fid_to_rel[cfid]
        elif root_fid not in outside_fids:
            hit_targets[root_fid] = ""
    if unsettled.difference(evicted, hit_targets.values()):
        return None, evicted  # unknown settle parent: re-list from the root
    return hit_targets, evicted


def try_scan_115_life_event(
    db: Session,
    *,
    source: MonitorSource,
    adapter: Any,
    root_fid: str,
    existing: dict[str, MonitorFileRecord],
    state: dict[str, Any],
    exts: tuple[str, ...],
    exclude_keywords: tuple[str, ...],
    offline_mode: bool,
    max_dirs: int,
    max_files: int,
    list_children_fn: Any,
    is_video_name_fn: Any,
    is_offline_bt_junk_fn: Any,
    get_size_fn: Any,
    join_rel_fn: Any,
    scanned_file_cls: Any,
    bluray_dirs: frozenset[str],
    offline_ignore_dirs: frozenset[str],
) -> StrategyScanResult | None:
    """115 生活事件驱动监控（v2.48.1 对齐 p115client 双游标 + 405 双向切换 + 未知目录反查）：
    无变更 0 次列目录，有变更仅定向扫描命中目录，异常 Fail-Closed 回退。
    """
    if not hasattr(adapter, "list_life_behavior_events"):
        return None
    cursor_ts = int(state.get("life_cursor_ts") or 0)
    cursor_id = int(state.get("life_cursor_id") or 0)
    if cursor_ts <= 0 or needs_full_reconcile(state):
        return None

    now_ts = int(time.time())
    # v2.50.0 (m-07): 共享账号级 405 通道容灾状态，避免与 delta_115 / life_115_daemon 状态割裂
    acc_for_state = _resolve_drive_account(db, source.account_name)
    shared_channel_state = dict(state)
    if acc_for_state is not None:
        try:
            from app.services.lsdir_engine.delta_115 import load_115_life_cursor

            acc_cursor = load_115_life_cursor(int(acc_for_state.id))
            if int(acc_cursor.get("web_fallback_until") or 0) > int(shared_channel_state.get("web_fallback_until") or 0):
                shared_channel_state["web_fallback_until"] = int(acc_cursor.get("web_fallback_until") or 0)
                shared_channel_state["proapi_405_count"] = int(acc_cursor.get("proapi_405_count") or 0)
        except Exception as ch_exc:
            logger.debug("load shared 115 405 state skipped: %s", ch_exc)
    prefer_channel = resolve_preferred_life_channel(shared_channel_state, now_ts=now_ts)
    try:
        try:
            ev_res = adapter.list_life_behavior_events(
                begin_time=cursor_ts,
                end_time=0,
                limit=200,
                from_id=cursor_id,
                prefer_channel=prefer_channel,
            )
        except TypeError:
            ev_res = adapter.list_life_behavior_events(begin_time=cursor_ts, end_time=now_ts, limit=200)
    except Exception as exc:
        logger.warning("115 monitor life_event failed source_id=%s err=%s, falling back to full_poll", source.id, exc)
        return None

    if not isinstance(ev_res, dict) or not ev_res.get("ok"):
        logger.info("115 monitor life_event unavailable source_id=%s err=%s, falling back", source.id, (ev_res or {}).get("error"))
        return None
    # v2.50.0 (B-13): 突发事件超过分页上限截断时 Fail-Closed 回退全量扫描，绝不推进游标吞掉旧事件
    if bool(ev_res.get("truncated")):
        logger.warning("115 monitor life_event truncated source_id=%s, falling back to full_poll", source.id)
        return None

    channel_used, next_405_cnt, next_fb_until = compute_405_failover_state(shared_channel_state, ev_res, now_ts=now_ts)
    events = list(ev_res.get("events") or [])
    candidate_fids: list[str] = []
    mutation_count = 0
    max_ev_id = max(cursor_id, int(ev_res.get("max_id") or 0))
    for ev in events:
        if not isinstance(ev, dict):
            continue
        try:
            eid = int(ev.get("event_id") or ev.get("id") or 0)
        except (TypeError, ValueError):
            eid = 0
        if eid > max_ev_id:
            max_ev_id = eid
        btype = int(ev.get("behavior_type") or 0)
        if btype not in LIFE_MUTATION_BEHAVIOR_TYPES:
            continue
        mutation_count += 1
        pid = str(ev.get("parent_id") or "").strip()
        if pid:
            candidate_fids.append(pid)
        if bool(ev.get("is_dir")) and str(ev.get("file_id") or "").strip():
            candidate_fids.append(str(ev["file_id"]).strip())

    # v2.50.0 (B-13): 空结果仅推进至 now_ts - 60 保留延迟重叠窗，避免吃掉延迟落盘事件
    raw_max_time = int(ev_res.get("max_time") or 0)
    if events and raw_max_time > 0:
        next_cursor_ts = max(cursor_ts, min(raw_max_time, now_ts))
    else:
        next_cursor_ts = max(cursor_ts, max(0, now_ts - 60))
    channel_patch = {
        "life_cursor_ts": next_cursor_ts,
        "life_cursor_id": max_ev_id,
        "active_channel": channel_used,
        "proapi_405_count": next_405_cnt,
        "web_fallback_until": next_fb_until,
    }
    unsettled_rels = _unsettled_parent_rels(source, existing)

    if mutation_count == 0 and not unsettled_rels:
        return StrategyScanResult(
            files=[],
            dirs_scanned=0,
            errors=[],
            strategy_used="life_event",
            strategy_detail=f"115 生活事件无写变更（{channel_used} · 0 次列目录）",
            pruned_dirs=0,
            fast_skipped=True,
            partial=True,
            scoped_evict_rel_dirs=set(),
            next_state_patch=channel_patch,
        )

    known_fid_to_rel = dict(state.get("dir_fid_to_rel") or {})
    known_fid_to_rel[str(root_fid)] = ""
    hit_targets, evicted = _life_targets(
        db, source, adapter, acc_for_state, str(root_fid), known_fid_to_rel, candidate_fids, unsettled_rels, existing,
    )
    if hit_targets is None:
        return None
    if not hit_targets:
        channel_patch["dir_fid_to_rel"] = known_fid_to_rel
        return StrategyScanResult(
            files=[],
            dirs_scanned=0,
            errors=[],
            strategy_used="life_event",
            strategy_detail=f"115 生活事件 {mutation_count} 条均在监控目录外（{channel_used} · 0 次列目录）",
            pruned_dirs=0,
            fast_skipped=True,
            partial=True,
            scoped_evict_rel_dirs=evicted,
            next_state_patch=channel_patch,
        )

    # v2.50.0 (B-10): 启用递归时对重叠父子 hit_targets 做祖先去重，并按 sf.fid 去重 scanned_files，
    # 彻底根治嵌套父+子目录同时命中触发 IntegrityError 与 stable_scans 双加！
    if bool(source.recursive) and len(hit_targets) > 1:
        ordered_hits = sorted(hit_targets.items(), key=lambda kv: (len(str(kv[1] or "")), str(kv[1] or "")))
        dedup_hits: dict[str, str] = {}
        kept_rels: list[str] = []
        for tfid, trel in ordered_hits:
            rn = str(trel or "").strip("/")
            if any(anc == "" or rn == anc or rn.startswith(anc + "/") for anc in kept_rels):
                continue
            dedup_hits[tfid] = rn
            kept_rels.append(rn)
        hit_targets = dedup_hits

    scanned_files: list[Any] = []
    seen_file_fids: set[str] = set()
    total_dirs = 0
    errors: list[str] = []
    touched_rels = evicted
    updated_fid_map = dict(known_fid_to_rel)

    for target_fid, target_rel in hit_targets.items():
        # 单目录事件优先递归扫该命中子目录，捕获其内部新创建子目录
        sub_files, sub_dirs, sub_errs, _p, _pp, _m, sub_fmap = walk_videos_with_mtime_prune(
            adapter, target_fid, recursive=bool(source.recursive), exts=exts,
            exclude_keywords=exclude_keywords, offline_mode=offline_mode,
            max_dirs=max(1, max_dirs - total_dirs),
            max_files=max(1, max_files - len(scanned_files)),
            enable_prune=False, prev_dir_mtimes={}, unsettled_rels=set(),
            list_children_fn=list_children_fn,
            is_video_name_fn=is_video_name_fn,
            is_offline_bt_junk_fn=is_offline_bt_junk_fn,
            get_size_fn=get_size_fn,
            join_rel_fn=join_rel_fn,
            scanned_file_cls=scanned_file_cls,
            bluray_dirs=bluray_dirs,
            offline_ignore_dirs=offline_ignore_dirs,
        )
        total_dirs += sub_dirs
        errors.extend(sub_errs)
        touched_rels.add(target_rel)
        for sf in sub_files:
            sf_fid = str(getattr(sf, "fid", "") or "").strip()
            if sf_fid and sf_fid in seen_file_fids:
                continue
            if sf_fid:
                seen_file_fids.add(sf_fid)
            full_rel = join_rel_fn(target_rel, sf.rel_path) if target_rel else sf.rel_path
            full_parent = join_rel_fn(target_rel, sf.parent_rel) if (target_rel and sf.parent_rel) else (target_rel or sf.parent_rel)
            sf.rel_path = full_rel
            sf.parent_rel = full_parent
            scanned_files.append(sf)
            touched_rels.add(full_parent)
        for cfid_k, crel_v in sub_fmap.items():
            full_crel = join_rel_fn(target_rel, crel_v) if (target_rel and crel_v) else (target_rel or crel_v)
            updated_fid_map[cfid_k] = full_crel
            touched_rels.add(full_crel)

    state_patch: dict[str, Any] = {"dir_fid_to_rel": updated_fid_map}
    if not errors:
        state_patch.update(channel_patch)

    return StrategyScanResult(
        files=scanned_files,
        dirs_scanned=total_dirs,
        errors=errors,
        strategy_used="life_event",
        strategy_detail=f"115 生活事件命中 {len(hit_targets)} 个目录（{channel_used} · {mutation_count} 条写事件，定向扫描 {total_dirs} 目录）",
        pruned_dirs=0,
        fast_skipped=False,
        partial=True,
        scoped_evict_rel_dirs=touched_rels,
        next_state_patch=state_patch,
    )


def try_scan_cloud_dirty_dirs(
    *,
    source: MonitorSource,
    adapter: Any,
    root_fid: str,
    dirty_rel_dirs: set[str] | None,
    existing: dict[str, MonitorFileRecord],
    state: dict[str, Any],
    exts: tuple[str, ...],
    exclude_keywords: tuple[str, ...],
    offline_mode: bool,
    max_dirs: int,
    max_files: int,
    extract_dir_fid_fn: Any,
    list_children_fn: Any,
    is_video_name_fn: Any,
    is_offline_bt_junk_fn: Any,
    get_size_fn: Any,
    join_rel_fn: Any,
    scanned_file_cls: Any,
    bluray_dirs: frozenset[str],
    offline_ignore_dirs: frozenset[str],
) -> StrategyScanResult | None:
    """v3.3.0 WP-6: 云盘分支真实消费 `dirty_rel_dirs` 定向子树快扫（无法定位 fid 时 Fail-Closed 回退）。"""
    if not source.recursive or not dirty_rel_dirs or needs_full_reconcile(state):
        return None
    norm_dirty = {str(d or "").replace("\\", "/").strip("/") for d in dirty_rel_dirs}
    unsettled_rels = _unsettled_parent_rels(source, existing)
    target_rels = norm_dirty | unsettled_rels
    if "" in target_rels or any(".." in rel.split("/") for rel in target_rels):
        return None

    known_fid_to_rel: dict[str, str] = dict(state.get("dir_fid_to_rel") or {})
    known_fid_to_rel[str(root_fid)] = ""
    rel_to_fid: dict[str, str] = {str(v).strip("/"): str(k) for k, v in known_fid_to_rel.items() if str(k).strip()}
    norm_source_dir = _norm_posix(source.dir_path)

    hit_targets: dict[str, str] = {}
    for trel in sorted(target_rels):
        tfid = rel_to_fid.get(trel)
        if callable(extract_dir_fid_fn) and (not tfid or callable(getattr(adapter, "get_fids", None))):
            full_target_dir = f"/{trel}" if norm_source_dir == "/" else f"{norm_source_dir}/{trel}"
            tfid = extract_dir_fid_fn(adapter, full_target_dir)
            if trel in rel_to_fid and tfid != rel_to_fid[trel]:
                known_fid_to_rel.pop(rel_to_fid[trel], None)
        if not tfid:
            return None  # Fail-Closed：任一脏目录无法定位 fid 时回退常规策略，绝不漏扫
        hit_targets[str(tfid)] = trel
        known_fid_to_rel[str(tfid)] = trel

    if bool(source.recursive) and len(hit_targets) > 1:
        ordered = sorted(hit_targets.items(), key=lambda kv: (len(kv[1]), kv[1]))
        dedup_hits: dict[str, str] = {}
        kept: list[str] = []
        for tfid, trel in ordered:
            if any(trel == anc or trel.startswith(anc + "/") for anc in kept):
                continue
            dedup_hits[tfid] = trel
            kept.append(trel)
        hit_targets = dedup_hits

    scanned_files: list[Any] = []
    seen_file_fids: set[str] = set()
    total_dirs = 0
    errors: list[str] = []
    touched_rels: set[str] = set()
    updated_fid_map = dict(known_fid_to_rel)

    for target_fid, target_rel in hit_targets.items():
        sub_files, sub_dirs, sub_errs, _p, _pp, _m, sub_fmap = walk_videos_with_mtime_prune(
            adapter, target_fid, recursive=bool(source.recursive), exts=exts,
            exclude_keywords=exclude_keywords, offline_mode=offline_mode,
            max_dirs=max(1, max_dirs - total_dirs), max_files=max(1, max_files - len(scanned_files)),
            enable_prune=False, prev_dir_mtimes={}, unsettled_rels=set(),
            list_children_fn=list_children_fn, is_video_name_fn=is_video_name_fn,
            is_offline_bt_junk_fn=is_offline_bt_junk_fn, get_size_fn=get_size_fn,
            join_rel_fn=join_rel_fn, scanned_file_cls=scanned_file_cls,
            bluray_dirs=bluray_dirs, offline_ignore_dirs=offline_ignore_dirs,
        )
        total_dirs += sub_dirs
        errors.extend(sub_errs)
        touched_rels.add(target_rel)
        for sf in sub_files:
            sf_fid = str(getattr(sf, "fid", "") or "").strip()
            if sf_fid and sf_fid in seen_file_fids:
                continue
            if sf_fid:
                seen_file_fids.add(sf_fid)
            sf.rel_path = join_rel_fn(target_rel, sf.rel_path) if target_rel else sf.rel_path
            sf.parent_rel = join_rel_fn(target_rel, sf.parent_rel) if (target_rel and sf.parent_rel) else (target_rel or sf.parent_rel)
            scanned_files.append(sf)
            touched_rels.add(sf.parent_rel)
        for cfid_k, crel_v in sub_fmap.items():
            full_crel = join_rel_fn(target_rel, crel_v) if (target_rel and crel_v) else (target_rel or crel_v)
            updated_fid_map[cfid_k] = full_crel
            touched_rels.add(full_crel)

    return StrategyScanResult(
        files=scanned_files,
        dirs_scanned=total_dirs,
        errors=errors,
        strategy_used="dirty_dir_targeted",
        strategy_detail=f"站内直推定向快扫 {len(hit_targets)} 个变动子目录（{total_dirs} 目录）",
        pruned_dirs=0,
        fast_skipped=False,
        partial=True,
        scoped_evict_rel_dirs=touched_rels,
        next_state_patch={"dir_fid_to_rel": updated_fid_map},
    )


def try_scan_aliyun_openapi_shortcut(
    *,
    source: MonitorSource,
    adapter: Any,
    existing: dict[str, MonitorFileRecord],
    state: dict[str, Any],
    root_fid: str = "",
) -> StrategyScanResult | None:
    """阿里云盘 OpenAPI `openFile/search` 按 `parent_file_id` 定向查与无变更短路（90s 索引延迟重叠窗）。"""
    if not hasattr(adapter, "search_recent_files"):
        return None
    since_iso = str(state.get("aliyun_last_updated_iso") or "").strip()
    if not since_iso or needs_full_reconcile(state):
        return None
    if _unsettled_parent_rels(source, existing):
        return None
    query_iso = since_iso
    try:
        dt_parsed = datetime.fromisoformat(since_iso.replace("Z", "+00:00"))
        if dt_parsed.tzinfo is None:
            dt_parsed = dt_parsed.replace(tzinfo=timezone.utc)
        query_iso = (dt_parsed - timedelta(seconds=90)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    except ValueError:
        query_iso = since_iso
    pfid = str(root_fid or "").strip() if not bool(source.recursive) else None
    try:
        try:
            res = adapter.search_recent_files(query_iso, limit=20, parent_file_id=pfid)
        except TypeError:
            res = adapter.search_recent_files(query_iso, limit=20)
    except Exception as exc:
        logger.warning("aliyun openapi search shortcut failed source_id=%s err=%s, falling back", source.id, exc)
        return None
    if not isinstance(res, dict) or not res.get("ok"):
        return None
    if int(res.get("count") or 0) == 0:
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        return StrategyScanResult(
            files=[],
            dirs_scanned=0,
            errors=[],
            strategy_used="mtime_prune",
            strategy_detail="阿里云盘 OpenAPI openFile/search 无新增变更（0 次列目录）",
            pruned_dirs=0,
            fast_skipped=True,
            partial=True,
            scoped_evict_rel_dirs=set(),
            next_state_patch={"aliyun_last_updated_iso": now_iso},
        )
    return None


def try_scan_baidu_fast_listall(
    *,
    source: MonitorSource,
    adapter: Any,
    exts: tuple[str, ...],
    exclude_keywords: tuple[str, ...],
    offline_mode: bool,
    max_files: int,
    is_video_name_fn: Any,
    is_offline_bt_junk_fn: Any,
    get_size_fn: Any,
    scanned_file_cls: Any,
    bluray_dirs: frozenset[str],
    offline_ignore_dirs: frozenset[str],
    state: dict[str, Any] | None = None,
    existing: dict[str, MonitorFileRecord] | None = None,
    is_manual_full: bool = False,
) -> StrategyScanResult | None:
    """百度网盘非根目录 `listall` 按时间倒序递归拉取（支持时间水位早停，每 6h 全量对账拉全树）。"""
    if not hasattr(adapter, "list_subtree_listall"):
        return None
    norm_root = _norm_posix(source.dir_path)
    if norm_root == "/":
        return None
    st_dict = state or {}
    last_wm = int(st_dict.get("baidu_last_mtime_ts") or 0)
    unsettled = _unsettled_parent_rels(source, existing or {})
    stop_wm: int | None = None
    if last_wm > 0 and not is_manual_full and not needs_full_reconcile(st_dict) and not unsettled:
        stop_wm = max(0, last_wm - 60)
    try:
        try:
            res = adapter.list_subtree_listall(
                norm_root, max_pages=30, limit=1000, order="time", desc=1, min_mtime_stop=stop_wm
            )
        except TypeError:
            res = adapter.list_subtree_listall(norm_root, max_pages=30, limit=1000, order="time", desc=1)
    except Exception as exc:
        logger.warning("baidu fast_listall monitor scan failed path=%s err=%s, falling back", norm_root, exc)
        return None
    if not isinstance(res, dict) or int(res.get("code", 1)) != 0 or bool(res.get("truncated")):
        return None

    early_stopped = bool(res.get("early_stopped"))
    raw_items = list(((res.get("data") or {}).get("list")) or [])
    max_seen_mtime = last_wm
    disc_prefixes: set[str] = set()
    dir_count = 1
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        try:
            mt = int(item.get("updated_at") or item.get("server_mtime") or 0)
            if mt > max_seen_mtime:
                max_seen_mtime = mt
        except (TypeError, ValueError):
            logger.debug("baidu listall mtime parse skipped for item")
        if not is_dir(item):
            continue
        dir_count += 1
        raw_path = _norm_posix(str(item.get("path") or item.get("full_path") or item.get("fid") or ""))
        name = get_name(item).strip().lower()
        if name in {"bdmv", "video_ts"} and raw_path.startswith(norm_root + "/"):
            parent_dir = raw_path.rsplit("/", 1)[0]
            rel_disc = parent_dir[len(norm_root) + 1 :].strip("/")
            disc_prefixes.add(rel_disc)

    files: list[Any] = []
    errors: list[str] = []
    for item in raw_items:
        if not isinstance(item, dict) or is_dir(item):
            continue
        raw_path = _norm_posix(str(item.get("path") or item.get("full_path") or item.get("fid") or ""))
        if not raw_path.startswith(norm_root + "/"):
            continue
        rel_path = raw_path[len(norm_root) + 1 :].strip("/")
        if not rel_path:
            continue
        if not bool(source.recursive) and "/" in rel_path:
            continue
        parent_rel = rel_path.rsplit("/", 1)[0] if "/" in rel_path else ""
        if parent_rel and _rel_matches_prefix(parent_rel, disc_prefixes):
            continue
        dir_parts = {p.lower() for p in parent_rel.split("/") if p}
        if dir_parts & bluray_dirs:
            continue
        if offline_mode and (dir_parts & offline_ignore_dirs):
            continue
        name = get_name(item).strip() or rel_path.rsplit("/", 1)[-1]
        if not is_video_name_fn(name, exts):
            continue
        if exclude_keywords and any(word in name.lower() for word in exclude_keywords):
            continue
        if offline_mode and is_offline_bt_junk_fn(name, parent_rel):
            continue
        size = get_size_fn(item)
        if offline_mode and size <= 0:
            continue
        fid = str(get_fid(item) or raw_path).strip()
        if not fid:
            continue
        files.append(
            scanned_file_cls(
                fid=fid, name=name, rel_path=rel_path, parent_rel=parent_rel,
                size=size, updated_at=str(get_updated_at(item) or ""), content_hash=content_digest(item),
            )
        )
        if len(files) >= max_files:
            errors.append(f"文件数量超过上限 {max_files}，本次扫描提前结束")
            break

    next_wm = max_seen_mtime if max_seen_mtime > 0 else int(time.time())
    return StrategyScanResult(
        files=files,
        dirs_scanned=dir_count,
        errors=errors,
        strategy_used="fast_listall",
        strategy_detail=(
            f"百度 listall 水位早停拉取 {len(raw_items)} 条目（命中 {len(files)} 个视频）"
            if early_stopped
            else f"百度 listall 极速拉取 {len(raw_items)} 条目（命中 {len(files)} 个视频）"
        ),
        pruned_dirs=0,
        fast_skipped=False,
        partial=early_stopped,
        scoped_evict_rel_dirs=set() if early_stopped else None,
        next_state_patch={"baidu_last_mtime_ts": next_wm},
    )


def walk_local_videos_smart(
    root_path: str,
    *,
    recursive: bool,
    exts: tuple[str, ...],
    exclude_keywords: tuple[str, ...],
    max_dirs: int,
    max_files: int,
    dirty_rel_dirs: set[str] | None,
    enable_mtime_prune: bool,
    prev_dir_mtimes: dict[str, str],
    unsettled_rels: set[str],
    is_video_name_fn: Any,
    join_rel_fn: Any,
    mtime_text_fn: Any,
    scanned_file_cls: Any,
    bluray_dirs: frozenset[str],
    prev_leaf_dirs: set[str] | None = None,
) -> StrategyScanResult:
    """本地目录智能扫描（v2.50.0 B-09/M-01/M-16）：
    - 全链路使用 `Path.resolve()` + `is_path_within()` 并跳过软链（杜绝 `../` 前缀越狱）；
    - `dirty_rel_dirs` 严格校验路径段与祖先不含 BDMV/VIDEO_TS 蓝光结构，且支持对新移入目录子树安全递归；
    - `mtime_prune` 严格限定为无子目录的叶子目录（彻底根治 2+ 层嵌套新集漏检）。
    """
    from app.core.net_safety import is_path_within

    root_p = Path(str(root_path or "").strip()).resolve()
    root = str(root_p)
    files: list[Any] = []
    errors: list[str] = []
    dirs_scanned = 0
    pruned_dirs = 0
    pruned_prefixes: set[str] = set()
    next_dir_mtimes: dict[str, str] = {}
    next_leaf_dirs: set[str] = set()
    known_leaves: set[str] = set(prev_leaf_dirs or ())

    def _has_bluray_ancestor_or_segment(rel_str: str, dir_p: Path) -> bool:
        segs = [s.strip().lower() for s in str(rel_str or "").replace("\\", "/").split("/") if s.strip()]
        if any(s in bluray_dirs for s in segs):
            return True
        # 检查当前目录及向上直至 root_p 任一祖先是否包含 BDMV/VIDEO_TS 子目录
        cur = dir_p
        while True:
            try:
                child_names = {entry.name.lower() for entry in os.scandir(cur) if entry.is_dir(follow_symlinks=False)}
                if child_names & {"bdmv", "video_ts"}:
                    return True
            except OSError as exc:
                logger.debug("local bluray ancestor scandir skipped dir=%s err=%s", cur, exc)
                break
            if cur == root_p or not is_path_within(cur.parent, root_p, strict_child=False):
                break
            cur = cur.parent
        return False

    if dirty_rel_dirs is not None:
        touched_rels: set[str] = set()
        seen_fids: set[str] = set()
        for rel in sorted(dirty_rel_dirs if recursive else {""}):
            raw_rel = str(rel or "").replace("\\", "/").strip()
            # 显式拦截相对路径遍历段（".."）
            raw_parts = [p for p in raw_rel.split("/") if p and p != "."]
            if any(p == ".." for p in raw_parts):
                continue
            norm_rel = "/".join(raw_parts)
            cand_raw = (root_p / Path(*raw_parts)) if raw_parts else root_p
            if cand_raw.is_symlink():
                continue
            try:
                target_p = cand_raw.resolve()
            except OSError as exc:
                logger.debug("local dirty dir resolve skipped path=%s err=%s", cand_raw, exc)
                continue
            if not is_path_within(target_p, root_p, strict_child=False) or not target_p.is_dir():
                continue
            if _has_bluray_ancestor_or_segment(norm_rel, target_p):
                continue

            # 若启用递归且脏目录本身是子目录（如整目录 mv 进来的 ShowA），安全递归扫其下子目录并避开软链/蓝光
            walk_iter = os.walk(str(target_p), followlinks=False) if (recursive and norm_rel) else [(str(target_p), [], sorted(os.listdir(str(target_p))))]
            try:
                for cur_dir_s, sub_dirs, file_names in walk_iter:
                    cur_p = Path(cur_dir_s)
                    if cur_p.is_symlink():
                        sub_dirs[:] = []
                        continue
                    cur_resolved = cur_p.resolve()
                    if not is_path_within(cur_resolved, root_p, strict_child=False):
                        sub_dirs[:] = []
                        continue
                    cur_rel = "" if cur_resolved == root_p else cur_resolved.relative_to(root_p).as_posix()
                    lower_subs = {str(d).strip().lower() for d in sub_dirs if str(d).strip()}
                    if lower_subs & {"bdmv", "video_ts"}:
                        sub_dirs[:] = []
                        continue
                    if sub_dirs:
                        sub_dirs[:] = [
                            d
                            for d in sorted(sub_dirs)
                            if str(d).strip().lower() not in bluray_dirs
                            and not (cur_p / d).is_symlink()
                        ]
                    touched_rels.add(cur_rel)
                    dirs_scanned += 1
                    if dirs_scanned > max_dirs:
                        errors.append(f"目录数量超过上限 {max_dirs}，本次扫描提前结束")
                        break
                    for name in sorted(file_names):
                        full_p = cur_p / name
                        if full_p.is_symlink() or not full_p.is_file():
                            continue
                        if not is_video_name_fn(name, exts):
                            continue
                        if exclude_keywords and any(w in name.lower() for w in exclude_keywords):
                            continue
                        full_str = str(full_p)
                        if full_str in seen_fids:
                            continue
                        seen_fids.add(full_str)
                        try:
                            size = int(full_p.stat().st_size)
                        except OSError as exc:
                            errors.append(f"stat 失败 path={full_str}: {exc}")
                            continue
                        files.append(
                            scanned_file_cls(
                                fid=full_str,
                                name=name,
                                rel_path=join_rel_fn(cur_rel, name),
                                parent_rel=cur_rel,
                                size=size,
                                updated_at=mtime_text_fn(full_str),
                            )
                        )
                        if len(files) >= max_files:
                            errors.append(f"文件数量超过上限 {max_files}，本次扫描提前结束")
                            break
            except OSError as exc:
                errors.append(f"读取本地目录失败 path={target_p}: {exc}")
                continue
        return StrategyScanResult(
            files=files,
            dirs_scanned=dirs_scanned,
            errors=errors,
            strategy_used="local_watch",
            strategy_detail=f"本地实时监听定向扫描 {len(touched_rels)} 个变动目录",
            pruned_dirs=0,
            fast_skipped=False,
            partial=True,
            scoped_evict_rel_dirs=touched_rels,
        )

    def _local_dir_has_subdirs(path_str: str) -> bool:
        try:
            with os.scandir(path_str) as it:
                for entry in it:
                    if entry.is_dir(follow_symlinks=False):
                        return True
        except OSError:
            return True
        return False

    for current, dirnames, filenames in os.walk(root, followlinks=False):
        cur_p = Path(current)
        if cur_p.is_symlink() or not is_path_within(cur_p.resolve(), root_p, strict_child=False):
            dirnames[:] = []
            continue
        rel_dir = os.path.relpath(current, root).replace(os.sep, "/")
        if rel_dir == ".":
            rel_dir = ""
        if not recursive:
            dirnames[:] = []
        else:
            lower_dirs = {str(d).strip().lower() for d in dirnames if str(d).strip()}
            if lower_dirs & {"bdmv", "video_ts"}:
                dirnames[:] = []
                continue
            if rel_dir and not dirnames:
                next_leaf_dirs.add(rel_dir)
            kept_dirs: list[str] = []
            for d in sorted(dirnames):
                if is_media_staging_name(d) or str(d).strip().lower() in bluray_dirs:
                    continue
                child_rel = join_rel_fn(rel_dir, d)
                child_abs = os.path.join(current, d)
                child_p = Path(child_abs)
                if child_p.is_symlink() or not is_path_within(child_p.resolve(), root_p, strict_child=True):
                    continue
                try:
                    mtime_token = str(int(os.stat(child_abs).st_mtime_ns))
                except OSError:
                    mtime_token = ""
                if mtime_token:
                    next_dir_mtimes[child_rel] = mtime_token
                # v2.50.0 (B-09): POSIX mtime 为非递归语义，仅当确认该目录不含子目录（叶子目录）时才允许剪枝！
                is_leaf_now = (not _local_dir_has_subdirs(child_abs))
                if is_leaf_now:
                    next_leaf_dirs.add(child_rel)
                if (
                    enable_mtime_prune
                    and is_leaf_now
                    and (not known_leaves or child_rel in known_leaves)
                    and mtime_token
                    and prev_dir_mtimes.get(child_rel) == mtime_token
                    and not any(ur == child_rel or ur.startswith(child_rel + "/") for ur in unsettled_rels)
                ):
                    pruned_dirs += 1
                    pruned_prefixes.add(child_rel)
                    continue
                kept_dirs.append(d)
            dirnames[:] = kept_dirs

        dirs_scanned += 1
        if dirs_scanned > max_dirs:
            errors.append(f"目录数量超过上限 {max_dirs}，本次扫描提前结束")
            break

        for name in sorted(filenames):
            if not is_video_name_fn(name, exts):
                continue
            if exclude_keywords and any(w in name.lower() for w in exclude_keywords):
                continue
            full = os.path.join(current, name)
            full_p = Path(full)
            if full_p.is_symlink() or not is_path_within(full_p.resolve(), root_p, strict_child=True):
                continue
            try:
                size = int(os.path.getsize(full))
            except OSError as exc:
                errors.append(f"stat 失败 path={full}: {exc}")
                continue
            files.append(
                scanned_file_cls(
                    fid=full,
                    name=name,
                    rel_path=join_rel_fn(rel_dir, name),
                    parent_rel=rel_dir,
                    size=size,
                    updated_at=mtime_text_fn(full),
                )
            )
            if len(files) >= max_files:
                errors.append(f"文件数量超过上限 {max_files}，本次扫描提前结束")
                return StrategyScanResult(
                    files=files,
                    dirs_scanned=dirs_scanned,
                    errors=errors,
                    strategy_used="local_watch" if enable_mtime_prune else "full_poll",
                    strategy_detail=f"本地扫描（剪枝跳过 {pruned_dirs} 个未变叶子目录）" if pruned_dirs else "本地标准遍历",
                    pruned_dirs=pruned_dirs,
                    partial=bool(pruned_prefixes),
                    pruned_rel_prefixes=pruned_prefixes,
                    next_state_patch={
                        "dir_mtimes": {**prev_dir_mtimes, **next_dir_mtimes},
                        "leaf_dirs": sorted(next_leaf_dirs),
                    },
                )

    return StrategyScanResult(
        files=files,
        dirs_scanned=dirs_scanned,
        errors=errors,
        strategy_used="local_watch" if enable_mtime_prune else "full_poll",
        strategy_detail=f"本地 mtime 剪枝扫描（跳过 {pruned_dirs} 个未变叶子目录）" if pruned_dirs else "本地目录完整扫描",
        pruned_dirs=pruned_dirs,
        partial=bool(pruned_prefixes),
        pruned_rel_prefixes=pruned_prefixes,
        next_state_patch={
            "dir_mtimes": {**prev_dir_mtimes, **next_dir_mtimes},
            "leaf_dirs": sorted(next_leaf_dirs),
        },
    )


def commit_strategy_state_after_scan(
    source_id: int,
    *,
    prev_state: dict[str, Any],
    result: StrategyScanResult,
    was_full_reconcile: bool,
    scan_started: datetime,
) -> None:
    if result.errors:
        return
    merged = dict(prev_state or {})
    merged.update(result.next_state_patch or {})
    # Events arriving during a long scan or delayed commit must be visible on the next pass.
    now_ts = int(scan_started.timestamp())
    merged["last_strategy_used"] = result.strategy_used
    merged["last_strategy_detail"] = result.strategy_detail
    merged["last_pruned_dirs"] = int(result.pruned_dirs or 0)
    merged["last_fast_skipped"] = bool(result.fast_skipped)
    merged["last_scan_at_ts"] = now_ts
    if was_full_reconcile:
        merged["last_full_reconcile_ts"] = now_ts
        # v2.50.0 (M-22): 6h 全量对账完成时无条件刷新 life_cursor_ts（不再用 setdefault 放任陈旧游标）
        merged["life_cursor_ts"] = max(int(merged.get("life_cursor_ts") or 0), now_ts)
        merged["aliyun_last_updated_iso"] = scan_started.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    try:
        save_source_strategy_state(int(source_id), merged)
    except Exception as exc:
        logger.debug("save monitor strategy state skipped source_id=%s err=%s", source_id, exc)
