"""v2.39.12: 全站统一「整理记录」总账 + 三档防复活彻底删除 + 全站复用「手动整理」引擎（零 DB 迁移）。

复用存量表：
- 监控整理的计划、批次、任务、来源和追剧转存明细
- `drive_account_lsdir_cache`（删/改/移后立即定向清理缓存防幽灵复活）
"""

from __future__ import annotations

from app.services.monitor_organize import episode_groups
from app.services.organize_records_query import (
    _format_storage_label, _join_path, _norm_path, _to_utc_iso, derive_identify_source,
)
from app.services.delete_protection import norm_cloud_path
from app.services._parts_b7_fix1 import manifest, links

from datetime import datetime, timezone
import fnmatch
import logging
import os
from pathlib import Path
import re
from app.services.monitor_organize.local_adapter import check_parents
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from sqlalchemy import String, cast, delete, select
from sqlalchemy.orm import Session

from app.core.errors import bad_request, not_found
from app.core.net_safety import validate_local_organize_path
from app.core.path_utils import matches_media_identity, escape_like as _escape_like
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.execution_logs_v2 import TaskExecutionFile
from app.models.monitor_file_record import MonitorFileRecord
from app.models.monitor_organize_run import MonitorOrganizePlanItem, MonitorOrganizeRun
from app.models.monitor_organize_task import MonitorOrganizeTask
from app.models.monitor_source import MonitorSource
from app.models.task import Task
from app.services import drive_trash, operation_logs
from app.services.account_resolver import resolve_write_adapter
from app.services.dl302_strm import load_effective_strm_config
from app.services.media_sync_hooks import resolve_strm_root_dir, sync_after_storage_mutation
from app.services.monitor_organize import applier, identify, identify_words, naming

logger = logging.getLogger(__name__)

_LOCAL_SOURCE_TYPES = {"local"}

def _wildcard_match(query: str, *fields: str | None) -> bool:
    q = str(query or "").strip().lower()
    if not q:
        return True
    has_wc = ("*" in q) or ("?" in q)
    pattern = q if has_wc else f"*{q}*"
    for field in fields:
        text = str(field or "").lower()
        if not text:
            continue
        if has_wc:
            if fnmatch.fnmatchcase(text, pattern) or fnmatch.fnmatchcase(text, f"*{pattern}*"):
                return True
        elif q in text:
            return True
    return False


def _normalize_status_bucket(raw_status: str) -> str:
    st = str(raw_status or "").strip().lower()
    if st in ("applied", "transferred", "success", "done"):
        return "success"
    if st in ("needs_confirm", "pending"):
        return "needs_confirm"
    if st in ("failed", "error"):
        return "failed"
    return "skipped"


def _collect_unified_records(db: Session, *, limit_per_table: int = 1200) -> list[dict[str, Any]]:
    """聚合 `monitor_organize_plan_items` 与 `task_execution_files` 为统一时间倒序记录流。"""
    accounts_by_name = {
        str(a.name): a for a in db.execute(select(DriveAccount)).scalars().all() if getattr(a, "name", None)
    }
    sources_by_id = {int(s.id): s for s in db.execute(select(MonitorSource)).scalars().all()}
    mo_tasks_by_id = {int(t.id): t for t in db.execute(select(MonitorOrganizeTask)).scalars().all()}
    drama_tasks_by_id = {int(t.id): t for t in db.execute(select(Task)).scalars().all()}

    records: list[dict[str, Any]] = []

    from app.services.organize_records_query import monitor_identity
    rows = db.execute(
            select(MonitorOrganizePlanItem, MonitorFileRecord.dest_path)
            .outerjoin(MonitorFileRecord, MonitorFileRecord.id == MonitorOrganizePlanItem.file_record_id)
            .order_by(MonitorOrganizePlanItem.id.desc())
            .limit(limit_per_table)
        ).all()
    plan_items = [item for item, _ in rows]
    needed_run_ids = list({int(item.run_id) for item in plan_items if item.run_id is not None})
    runs_by_id: dict[int, MonitorOrganizeRun] = {}
    for offset in range(0, len(needed_run_ids), 500):
        chunk = needed_run_ids[offset : offset + 500]
        for r in db.execute(select(MonitorOrganizeRun).where(MonitorOrganizeRun.id.in_(chunk))).scalars().all():
            runs_by_id[int(r.id)] = r

    bindings = episode_groups.record_order_fields(db, plan_items, runs_by_id, mo_tasks_by_id)
    for item, recorded_dest in rows:
        run = runs_by_id.get(int(item.run_id))
        task = mo_tasks_by_id.get(int(run.task_id)) if run is not None else None
        src_id = int(task.source_id) if (task is not None and task.source_id) else (int(run.source_id) if (run is not None and run.source_id) else None)
        src = sources_by_id.get(src_id) if src_id is not None else None
        src_type = str(getattr(src, "source_type", "account") or "account").strip().lower()
        is_local = src_type in _LOCAL_SOURCE_TYPES
        acc_name = "" if is_local else str(getattr(src, "account_name", "") or "")
        acc = accounts_by_name.get(acc_name)
        drive_type = "local" if is_local else str(getattr(acc, "drive_type", "") or "cloud")
        storage_label = _format_storage_label(is_local, acc_name, drive_type)

        target_root = str(getattr(task, "target_root", "") or getattr(src, "dir_path", "") or "").strip()
        target_dir_full = (_join_path(target_root, item.target_dir)
            if (item.target_dir and target_root and not re.match(r"^(?:/|[A-Za-z]:[\\/])", str(item.target_dir)))
            else _norm_path(item.target_dir or target_root))
        target_full_path = _join_path(target_dir_full, item.target_name) if item.target_name else target_dir_full
        fid, target_full_path = monitor_identity(item, drive_type, target_full_path, recorded_dest)
        created_dt = getattr(item, "created_at", None) or (getattr(run, "finished_at", None) if run else None) or (getattr(run, "started_at", None) if run else None)

        records.append(
            {
                "record_id": f"plan:{item.id}",
                "raw_id": int(item.id),
                "source_kind": "monitor",
                "source_id": src_id,
                "source_label": "监控整理",
                "task_id": int(task.id) if task is not None else None,
                "task_name": str(task.name) if task is not None else "",
                "run_id": int(item.run_id),
                "storage_kind": "local" if is_local else "cloud",
                "storage_label": storage_label,
                "account_id": int(acc.id) if acc is not None else None,
                "account_name": acc_name,
                "drive_type": drive_type,
                "fid": fid,
                "origin_name": str(item.origin_name or ""),
                "origin_path": _norm_path(item.origin_path),
                "target_dir": target_dir_full,
                "target_name": str(item.target_name or ""),
                "target_path": target_full_path,
                "action": str(item.action or "move"),
                "status": _normalize_status_bucket(item.status),
                "raw_status": str(item.status or ""),
                "media_type": str(item.media_type or ""),
                "title": str(item.title or "").strip() or str(item.origin_name or ""),
                "year": item.year,
                "season": item.season,
                "episode": item.episode,
                "tmdb_id": item.tmdb_id,
                **bindings.get(item.id, {}),
                "category": str(item.category or ""),
                "file_size": 0,
                "identify_stage": str(getattr(item, "identify_stage", "") or ""),
                "identify_source": derive_identify_source(
                    getattr(item, "identify_stage", None),
                    str(item.reason or ""),
                    is_override=bool(getattr(item, "is_override", False)),
                    tmdb_id=item.tmdb_id,
                    error=str(item.error or ""),
                ),
                "reason": str(item.error or item.reason or ""),
                "created_at": _to_utc_iso(created_dt),
                "_sort_ts": created_dt.timestamp() if created_dt is not None else 0.0,
            }
        )

    # 2) 追剧转存明细
    drama_files = (
        db.execute(
            select(TaskExecutionFile)
            .order_by(TaskExecutionFile.id.desc())
            .limit(limit_per_table)
        )
        .scalars()
        .all()
    )
    for row in drama_files:
        task = drama_tasks_by_id.get(int(row.task_id))
        acc_name = str(getattr(task, "account_name", "") or "")
        acc = accounts_by_name.get(acc_name)
        drive_type = str(getattr(acc, "drive_type", "") or "cloud")
        savepath = _norm_path(getattr(task, "savepath", "") or "")
        rel_dir = str(row.relative_dir or "").strip().strip("/")
        target_dir = _join_path(savepath, rel_dir) if rel_dir else savepath
        eff_name = str(row.target_name or row.origin_name or "")
        target_path = _join_path(target_dir, eff_name) if eff_name else target_dir
        parsed = identify.parse_media_name(eff_name, parent_dir=savepath)
        tmdb_id_val = getattr(task, "tmdb_id", None) if task is not None else None
        mt_val = str(getattr(task, "tmdb_media_type", "") or parsed.media_type or "tv")
        title_val = str(getattr(task, "taskname", "") or parsed.title or eff_name)
        created_dt = getattr(row, "created_at", None)

        records.append(
            {
                "record_id": f"drama:{row.id}",
                "raw_id": int(row.id),
                "source_kind": "drama",
                "source_label": "追剧转存",
                "task_id": int(row.task_id),
                "task_name": str(getattr(task, "taskname", "") or f"任务 #{row.task_id}"),
                "run_id": int(row.execution_id),
                "storage_kind": "cloud",
                "storage_label": _format_storage_label(False, acc_name, drive_type),
                "account_id": int(acc.id) if acc is not None else None,
                "account_name": acc_name,
                "drive_type": drive_type,
                "fid": str(row.saved_fid or ""),
                "origin_name": str(row.origin_name or ""),
                "origin_path": _join_path(target_dir, row.origin_name),
                "target_dir": target_dir,
                "target_name": eff_name,
                "target_path": target_path,
                "action": "transfer",
                "status": _normalize_status_bucket(row.status),
                "raw_status": str(row.status or ""),
                "media_type": mt_val,
                "title": title_val,
                "year": parsed.year,
                "season": parsed.season,
                "episode": parsed.episode,
                "tmdb_id": int(tmdb_id_val) if tmdb_id_val else None,
                "episode_order_mode": getattr(task, "episode_order_mode", "aired"),
                "episode_group_id": getattr(task, "tmdb_episode_group_id", None),
                "category": "追剧转存",
                "file_size": int(row.file_size or 0),
                "identify_stage": "tmdb" if tmdb_id_val else "rule",
                "identify_source": derive_identify_source(
                    "tmdb" if tmdb_id_val else "rule",
                    str(row.reason or ""),
                    is_override=False,
                    tmdb_id=int(tmdb_id_val) if tmdb_id_val else None,
                ),
                "reason": str(row.reason or ""),
                "created_at": _to_utc_iso(created_dt),
                "_sort_ts": created_dt.timestamp() if created_dt is not None else 0.0,
            }
        )

    records.sort(key=lambda r: (r["_sort_ts"], r["raw_id"]), reverse=True)
    return records


def list_organize_records(
    db: Session, *, q: str = "", storage: str = "all", account_name: str = "",
    source: str = "all", status: str = "all", identify_source: str = "all",
    group_by: str = "item", page: int = 1, page_size: int = 30,
) -> dict[str, Any]:
    """查询全站统一整理记录（委派至纯只读 SQL 模块 `organize_records_query`）。"""
    from app.services import organize_records_query
    return organize_records_query.list_organize_records_sql(
        db, q=q, storage=storage, account_name=account_name, source=source,
        status=status, identify_source=identify_source, group_by=group_by, page=page, page_size=page_size,
    )


def list_work_record_items(db: Session, *, work_key: str, limit: int = 500) -> dict[str, Any]:
    from app.services import organize_records_query
    return organize_records_query.list_work_record_items(db, work_key=work_key, limit=limit)


def ignore_organize_records(db: Session, *, record_ids: list[str]) -> dict[str, Any]:
    from app.services import organize_records_query
    return organize_records_query.ignore_organize_records(db, record_ids=record_ids)


def _resolve_records_by_ids(db: Session, record_ids: list[str]) -> list[dict[str, Any]]:
    from app.services import organize_records_query

    ordered_keys: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    mon_ids: list[int] = []
    dr_ids: list[int] = []
    for raw in record_ids or []:
        rid_str = str(raw or "").strip()
        if rid_str.startswith("plan:") and rid_str[5:].isdigit():
            k = ("monitor", int(rid_str[5:]))
            if k not in seen:
                seen.add(k)
                ordered_keys.append(k)
                mon_ids.append(k[1])
        elif rid_str.startswith("drama:") and rid_str[6:].isdigit():
            k = ("drama", int(rid_str[6:]))
            if k not in seen:
                seen.add(k)
                ordered_keys.append(k)
                dr_ids.append(k[1])
    if not ordered_keys:
        return []
    accounts_by_name = {
        str(a.name): a
        for a in db.execute(select(DriveAccount)).scalars().all()
        if getattr(a, "name", None)
    }
    mon_map = organize_records_query._hydrate_monitor_rows(db, mon_ids, accounts_by_name, for_delete=True) if mon_ids else {}
    if dr_ids:
        db.scalars(select(TaskExecutionFile).where(TaskExecutionFile.id.in_(dr_ids))
                   .execution_options(populate_existing=True)).all()
    dr_map = organize_records_query._hydrate_drama_rows(db, dr_ids, accounts_by_name, parse_media=True) if dr_ids else {}
    for records, model in ((mon_map, MonitorOrganizePlanItem), (dr_map, TaskExecutionFile)):
        if records:
            fid = model.fid if model is MonitorOrganizePlanItem else model.saved_fid
            for pk, created, raw_fid in db.execute(select(model.id, cast(model.created_at, String), fid).where(model.id.in_(records))):
                records[pk].update(_created_at=created, _db_fid=raw_fid)
    out: list[dict[str, Any]] = []
    for kind, pk in ordered_keys:
        row = mon_map.get(pk) if kind == "monitor" else dr_map.get(pk)
        if row is not None:
            out.append(row)
    return out


def cleanup_owned_strm_for_local_rows(db: Session, local_rows: list[dict[str, Any]]) -> tuple[int, list[str]]:
    """本地记录没有云端生成凭据。显式选择的 .strm 已随源文件处理。"""
    return 0, []


def _find_related_drama_tasks(db: Session, records: list[dict[str, Any]]) -> list[Task]:
    tmdb_ids = {int(r["tmdb_id"]) for r in records if r.get("tmdb_id")}
    titles = {str(r["title"] or "").strip().lower() for r in records if str(r.get("title") or "").strip()}
    drama_task_ids = {int(r["task_id"]) for r in records if r.get("source_kind") == "drama" and r.get("task_id")}
    all_tasks = db.execute(select(Task)).scalars().all()
    matched: list[Task] = []
    seen_ids: set[int] = set()
    for t in all_tasks:
        tid = int(t.id)
        if tid in seen_ids:
            continue
        t_tmdb = int(t.tmdb_id) if getattr(t, "tmdb_id", None) else None
        t_name = str(t.taskname or "").strip().lower()
        if tid in drama_task_ids or (t_tmdb and t_tmdb in tmdb_ids) or (t_name and t_name in titles):
            seen_ids.add(tid)
            matched.append(t)
    return matched


_GENERIC_PARENT_RE = re.compile(
    r"^(?:season\s*\d+|s\d{1,2}|specials?|sp|ova|oad|第[0-9一二三四五六七八九十百]+季|cd\d+|disc\s*\d+|part\s*\d+)$",
    re.I,
)


def _path_segments_no_ext(raw_path: str) -> list[str]:
    norm = str(raw_path or "").strip().replace("\\", "/")
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return []
    parts[-1] = Path(parts[-1]).stem
    return [p for p in parts if p]


def _extract_strm_decoded_path(strm_file: Path) -> str:
    """读取 .strm 目标 URL 并解码为规范化路径（用于精确比对，防跨作品误删）。"""
    try:
        raw = strm_file.read_text(encoding="utf-8", errors="ignore").strip().splitlines()
        if not raw:
            return ""
        url = raw[0].strip()
        if not url:
            return ""
        parsed = urlparse(url)
        if parsed.scheme in ("http", "https"):
            qs = parse_qs(parsed.query)
            for key in ("path", "file_path", "target_path", "p"):
                vals = qs.get(key)
                if vals and vals[0]:
                    return _norm_path(unquote(vals[0]))
            p_dec = unquote(parsed.path or "")
            return _norm_path(p_dec)
        return _norm_path(unquote(url))
    except OSError as exc:
        logger.debug("read strm target failed %s: %s", strm_file, exc)
        return ""


def _build_required_suffix(segs: list[str]) -> str | None:
    """从规范路径段提取至少 2 段（若父目录是 Season xx 等泛化目录则至少 3 段）的小写后缀。"""
    if len(segs) < 2:
        return None
    parent = segs[-2].strip()
    if _GENERIC_PARENT_RE.match(parent):
        if len(segs) < 3:
            return None
        return "/".join(s.lower() for s in segs[-3:])
    return "/".join(s.lower() for s in segs[-2:])


def _find_matching_strm_files(db: Session, records: list[dict[str, Any]]) -> list[Path]:
    """只供手动刮削查找候选，不能用作删除凭据。"""
    strm_root = resolve_strm_root_dir(db)
    if not str(strm_root) or not strm_root.exists():
        return []

    exact_full_paths: set[str] = set()
    exact_dir_prefixes: set[str] = set()
    multi_seg_suffixes: set[str] = set()
    dir_seg_suffixes: set[str] = set()

    for r in records:
        is_dir = bool(r.get("is_dir"))
        for raw_p in (r.get("target_path"), r.get("origin_path")):
            norm = _norm_path(raw_p)
            if not norm or norm == "/":
                continue
            norm_low = norm.lower()
            if is_dir:
                exact_dir_prefixes.add(norm_low.rstrip("/") + "/")
                dir_segs = [s.lower() for s in norm.strip("/").split("/") if s]
                if len(dir_segs) >= 2:
                    dir_seg_suffixes.add("/".join(dir_segs[-2:]))
                elif len(dir_segs) == 1 and not _GENERIC_PARENT_RE.match(dir_segs[0]) and len(dir_segs[0]) >= 3:
                    dir_seg_suffixes.add(dir_segs[0])
            else:
                exact_full_paths.add(norm_low)
                # 也去掉扩展名后保存一份无后缀路径，便于兼容 .strm URL 路径比对
                no_ext_segs = _path_segments_no_ext(norm)
                if no_ext_segs:
                    req_suf = _build_required_suffix(no_ext_segs)
                    if req_suf:
                        multi_seg_suffixes.add(req_suf)

    if not (exact_full_paths or exact_dir_prefixes or multi_seg_suffixes or dir_seg_suffixes):
        return []

    hits: list[Path] = []
    try:
        for p in strm_root.rglob("*.strm"):
            matched = False
            try:
                rel_parts = list(p.relative_to(strm_root).parts)
            except ValueError:
                rel_parts = []

            if rel_parts:
                rel_no_ext = "/".join([*rel_parts[:-1], Path(rel_parts[-1]).stem]).lower()
                rel_dir_path = "/".join(rel_parts[:-1]).lower()
                for suf in multi_seg_suffixes:
                    if rel_no_ext == suf or rel_no_ext.endswith("/" + suf):
                        matched = True
                        break
                if not matched and dir_seg_suffixes and rel_dir_path:
                    padded = f"/{rel_dir_path}/"
                    for dsuf in dir_seg_suffixes:
                        if f"/{dsuf}/" in padded:
                            matched = True
                            break

            if not matched and (exact_full_paths or exact_dir_prefixes):
                decoded = _extract_strm_decoded_path(p).lower()
                if decoded:
                    for ep in exact_full_paths:
                        if decoded == ep or decoded.endswith(ep):
                            matched = True
                            break
                    if not matched:
                        for dp in exact_dir_prefixes:
                            if dp in decoded or decoded.startswith(dp):
                                matched = True
                                break

            if matched:
                hits.append(p)
                if len(hits) >= 200:
                    break
    except OSError as exc:
        logger.debug("scan strm dir failed: %s", exc)
    return hits


find_matching_strm_files = _find_matching_strm_files
find_related_drama_tasks = _find_related_drama_tasks


def _collect_fid_descendant_rows(
    db: Session,
    *,
    account_id: int,
    seed_fids: set[str],
) -> list[tuple[int, str, bool, str]]:
    """按 fid / parent_fid 有界 BFS 收集全部后代缓存行，兜底 115 等网盘目录/文件名含 `/` 导致前缀不匹配的孤儿缓存。"""
    clean_seeds = {str(f or "").strip() for f in seed_fids if str(f or "").strip() and str(f or "").strip() not in ("0", "root", "/")}
    if not clean_seeds:
        return []
    visited_fids: set[str] = set()
    frontier = list(clean_seeds)
    collected: dict[int, tuple[int, str, bool, str]] = {}
    for _depth in range(16):
        batch_fids = [f for f in frontier if f not in visited_fids]
        if not batch_fids:
            break
        visited_fids.update(batch_fids)
        next_frontier: list[str] = []
        for idx in range(0, len(batch_fids), 200):
            chunk = batch_fids[idx : idx + 200]
            rows = db.execute(
                select(
                    DriveAccountLsdirCache.id,
                    DriveAccountLsdirCache.full_path,
                    DriveAccountLsdirCache.is_dir,
                    DriveAccountLsdirCache.fid,
                ).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    (DriveAccountLsdirCache.fid.in_(chunk))
                    | (DriveAccountLsdirCache.parent_fid.in_(chunk)),
                )
            ).all()
            for row_id, fpath, is_dir, rfid in rows:
                rid = int(row_id)
                rfid_s = str(rfid or "").strip()
                if rid not in collected:
                    collected[rid] = (rid, str(fpath or ""), bool(is_dir), rfid_s)
                if rfid_s and rfid_s not in visited_fids and rfid_s not in ("0", "root", "/"):
                    next_frontier.append(rfid_s)
        frontier = next_frontier
    return list(collected.values())


def collect_lsdir_cache_cascade_items(
    db: Session,
    *,
    account_id: int | None,
    paths: list[str],
    fids: list[str] | None = None,
) -> list[dict[str, Any]]:
    """在清理缓存前找出仅靠 `full_path` 前缀无法命中的 `fid/parent_fid` 级联后代项，供 O(1) STRM 同步一并清理。"""
    if not account_id or (not paths and not fids):
        return []
    norm_paths = [_norm_path(p) for p in (paths or []) if _norm_path(p) and _norm_path(p) != "/"]
    seed_fids: set[str] = {str(f or "").strip() for f in (fids or []) if str(f or "").strip()}
    for norm in norm_paths:
        rows = db.execute(
            select(DriveAccountLsdirCache.fid).where(
                DriveAccountLsdirCache.account_id == int(account_id),
                DriveAccountLsdirCache.full_path == norm,
            )
        ).scalars().all()
        seed_fids.update(str(x or "").strip() for x in rows if str(x or "").strip())
    if not seed_fids:
        return []
    desc = _collect_fid_descendant_rows(db, account_id=int(account_id), seed_fids=seed_fids)
    extra: list[dict[str, Any]] = []
    seen_paths: set[str] = set(norm_paths)
    for _rid, fpath, is_dir, rfid in desc:
        np = _norm_path(fpath)
        if not np or np == "/" or np in seen_paths:
            continue
        if any(np == p or np.startswith(p.rstrip("/") + "/") for p in norm_paths):
            continue
        seen_paths.add(np)
        extra.append({"path": np, "is_dir": is_dir, "fid": rfid})
    return extra


def invalidate_lsdir_cache_for_paths(
    db: Session,
    *,
    account_id: int | None,
    paths: list[str],
    fids: list[str] | None = None,
) -> int:
    """站内写操作（删/移/改名）后当场定向清理对应目录与文件缓存（路径前缀 + fid/parent_fid 双级联，杜绝含 `/` 文件名残条）。"""
    if not account_id or (not paths and not fids):
        return 0
    acc_id = int(account_id)
    seed_fids: set[str] = {str(f or "").strip() for f in (fids or []) if str(f or "").strip()}
    norm_paths = [_norm_path(raw) for raw in (paths or []) if _norm_path(raw) and _norm_path(raw) != "/"]
    for norm in norm_paths:
        hit_fids = db.execute(
            select(DriveAccountLsdirCache.fid).where(
                DriveAccountLsdirCache.account_id == acc_id,
                DriveAccountLsdirCache.full_path == norm,
            )
        ).scalars().all()
        seed_fids.update(str(x or "").strip() for x in hit_fids if str(x or "").strip())

    cascade_ids = [rid for rid, _fp, _d, _fid in _collect_fid_descendant_rows(db, account_id=acc_id, seed_fids=seed_fids)]
    deleted_total = 0
    for norm in norm_paths:
        escaped_prefix = _escape_like(norm.rstrip("/") + "/")
        res = db.execute(
            delete(DriveAccountLsdirCache).where(
                DriveAccountLsdirCache.account_id == acc_id,
                (DriveAccountLsdirCache.full_path == norm)
                | (DriveAccountLsdirCache.full_path.like(escaped_prefix + "%", escape="\\")),
            )
        )
        deleted_total += int(res.rowcount or 0)
    for idx in range(0, len(cascade_ids), 300):
        chunk = cascade_ids[idx : idx + 300]
        res = db.execute(
            delete(DriveAccountLsdirCache).where(
                DriveAccountLsdirCache.account_id == acc_id,
                DriveAccountLsdirCache.id.in_(chunk),
            )
        )
        deleted_total += int(res.rowcount or 0)
    return deleted_total


def _media_refusal(row):
    """预览、执行和锁内复核必须依据相同的落盘记录。计划路径不能证明归属。"""
    path = row.get("target_path")
    if row.get("status") != "success" or not path or not row.get("target_name"):
        return "这条记录没有成功整理文件，只能删除记录"
    if row.get("storage_kind") == "local":
        saved = row.get("target_identity")
        if row.get("raw_status") != "applied" or not isinstance(saved, dict) or not saved.get("st_ino"):
            return "无法确认这份本地正片由本次整理写入，只能删除记录"
        try:
            check_parents(path)
            validate_local_organize_path(path, field_name="target_path")
        except (OSError, ValueError, RuntimeError):
            return "无法确认文件位置安全，已保留本地正片"
        if not matches_media_identity(path, saved):
            return "目标文件已改变或找不到，已保留本地正片"
    else:
        fid = str(row.get("fid") or "").strip()
        if (not row.get("account_id") or not fid or applier._is_path_fid(fid)
                or fid.startswith("olp:") or (row.get("source_kind") == "monitor"
                    and row.get("target_identity") != {"path": path, "fid": fid})):
            return "无法确认网盘文件由本次整理写入，只能删除记录"
    return ""


def _media_rows(rows, errors):
    eligible = []
    for row in rows:
        reason = _media_refusal(row)
        if reason:
            errors.append(f"{row.get('target_name') or row.get('origin_name') or '所选文件'}：{reason}")
        else:
            eligible.append(row)
    return eligible


def _local_protection_paths(rows):
    return [r["target_path"] for r in rows if r.get("storage_kind") == "local"
            and r.get("raw_status") == "applied" and r.get("target_path")]


def prepare_media_delete(db, rows, errors, allow_permanent_delete, *, mode, preview_token):
    from app.services import delete_protection

    if len(rows) > delete_protection.MAX_DELETE_BATCH:
        raise bad_request("DRIVE_TRASH_LIMIT_EXCEEDED", f"单次最多删除 {delete_protection.MAX_DELETE_BATCH} 项，请分批操作")
    local, grouped, contexts = [], {}, {}
    eligible = _media_rows(rows, errors)
    for row in eligible:
        if row["storage_kind"] == "local":
            local.append(row)
        else:
            grouped.setdefault(row["account_id"], []).append(
                {"path": row["target_path"], "fid": row["fid"], "is_dir": False})
    delete_protection.assert_no_protected_delete_conflicts(
        db, storage_kind="local", paths=_local_protection_paths(rows))
    for aid, items in grouped.items():
        delete_protection.assert_no_protected_delete_conflicts(
            db, storage_kind="cloud", account_id=aid, paths=[it["path"] for it in items])
        ctx = delete_protection.prepare_cloud_delete_account(
            db, account_id=aid, items=items, allow_permanent_delete=allow_permanent_delete)
        ctx["records"] = [row for row in eligible if row["account_id"] == aid]
        contexts[aid] = ctx
    if eligible or preview_token:
        planned = {aid: ctx["links"] for aid, ctx in contexts.items()}
        manifest.check_records(db, mode, eligible, planned, preview_token)
    return eligible, local, contexts


def delete_local_media(local, errors, acquire_write, bind):
    succeeded = []
    for row in local:
        path = row["target_path"]
        try:
            with acquire_write("local", paths=[path], owner="organize_records:delete", wait_seconds=5.0):
                manifest.recheck_records(bind, [row])
                reason = _media_refusal(row)
                if reason:
                    errors.append(f"{path}：{reason}")
                    continue
                Path(path).unlink()
                succeeded.append(row)
        except Exception as exc:
            errors.append(f"删除本地文件失败 {path}：{exc}")
    return succeeded


def delete_history_rows(db, rows, mode):
    # 仅删记录时保留监控文件索引。不得按计划路径清掉另一批次的文件记录。
    deleted = 0
    for kind, model in (("monitor", MonitorOrganizePlanItem), ("drama", TaskExecutionFile)):
        selected = [r for r in rows if r["source_kind"] == kind]
        if not selected:
            continue
        if mode == "record_only":
            deleted += int(db.execute(delete(model).where(model.id.in_([r["raw_id"] for r in selected]))).rowcount or 0)
            continue
        run = model.run_id if kind == "monitor" else model.execution_id
        fid = model.fid if kind == "monitor" else model.saved_fid
        for row in selected:
            result = db.execute(delete(model).where(model.id == row["raw_id"], run == row["run_id"],
                                                    fid == row["_db_fid"], model.status == row["raw_status"],
                                                    cast(model.created_at, String) == row["_created_at"]))
            if result.rowcount != 1:
                raise bad_request("VALIDATION_ERROR", "整理记录已变化，请重新预览")
            deleted += 1
    if mode != "record_only":
        from app.services.drive_account_lsdir_cache import compact_lsdir_cache_fid
        for row in rows:
            if row.get("file_record_id") and row.get("source_id"):
                db.execute(delete(MonitorFileRecord).where(
                    MonitorFileRecord.id == row["file_record_id"], MonitorFileRecord.source_id == row["source_id"],
                    MonitorFileRecord.fid == compact_lsdir_cache_fid(row["fid"], row["drive_type"]),
                    MonitorFileRecord.dest_path == row["target_path"]))
    return deleted


def preview_thorough_delete(
    db: Session,
    *,
    record_ids: list[str],
    mode: str = "record_only",
) -> dict[str, Any]:
    """三档删除前的影响范围预览（含跨账号/本地受保护校验、10 盘能力矩阵与 O(1) STRM 预览）。"""
    from app.services import delete_protection

    rows = _resolve_records_by_ids(db, record_ids)
    if not rows:
        raise not_found("ORGANIZE_RECORD_NOT_FOUND", "未找到选中的整理记录")

    cloud_targets: list[dict[str, Any]] = []
    local_targets: list[str] = []
    grouped: dict[tuple[str, int | None, str], list[dict[str, Any]]] = {}
    cloud_dts: list[str] = []
    refused = []
    media_rows = _media_rows(rows, refused) if mode != "record_only" else []
    for r in media_rows:
        tp = r["target_path"]
        sk = str(r.get("storage_kind") or "cloud")
        aid = int(r["account_id"]) if r.get("account_id") else None
        aname = str(r.get("account_name") or "")
        if sk == "cloud" and tp:
            cloud_targets.append({"account_name": aname, "path": tp, "fid": str(r.get("fid") or "")})
            if r.get("drive_type"):
                cloud_dts.append(str(r["drive_type"]))
        elif sk == "local" and tp:
            local_targets.append(tp)
        if tp:
            grouped.setdefault((sk, aid, aname), []).append({"path": tp, "fid": str(r.get("fid") or ""), "is_dir": False})

    protected_conflicts = delete_protection.find_protected_delete_conflicts(
        db, storage_kind="local", paths=_local_protection_paths(rows)) if mode != "record_only" else []
    planned = {}
    strm_files: list[str] = []
    strm_file_count = 0
    rec_files, rec_bytes = 0, 0
    for (sk, aid, aname), grp_items in grouped.items():
        if sk == "cloud":
            protected_conflicts.extend(delete_protection.find_protected_delete_conflicts(
                db, storage_kind=sk, account_id=aid, account_name=aname, paths=[x["path"] for x in grp_items]))
            planned[aid] = links.cloud_links(db, aid, grp_items)
            sp = links.preview(planned[aid])
        else:
            sp = delete_protection.preview_strm_impact(db, storage_kind=sk, account_id=aid, items=grp_items)
        strm_file_count += sp["strm_file_count"]
        strm_files.extend(sp["strm_files"][:50 - len(strm_files)])
        rec = delete_protection.summarize_recursive_delete_impact(db, storage_kind=sk, account_id=aid, items=grp_items)
        rec_files += int(rec["recursive_file_count"])
        rec_bytes += int(rec["recursive_total_bytes"])

    safety = delete_protection.resolve_delete_safety_meta(cloud_dts if mode != "record_only" else [])
    related_tasks = _find_related_drama_tasks(db, media_rows) if mode == "thorough" and media_rows else []
    exceeds_batch = (mode != "record_only") and (len(rows) > delete_protection.MAX_DELETE_BATCH)
    warnings: list[str] = []
    if refused:
        warnings.append(f"有 {len(refused)} 条记录和对应文件会保留。如需清理这些记录，请选择“只删记录”。")
        warnings.extend(refused[:5])
    if safety["will_soft_delete"]:
        warnings.append("所含天翼等网盘将自动移入云盘 /_回收 目录保留 30 天（可随时还原）。")
    return {
        "mode": mode, "record_count": len(rows), "cloud_files": cloud_targets[:50], "cloud_file_count": len(cloud_targets),
        "local_files": local_targets[:50], "local_file_count": len(local_targets),
        "preview_token": manifest.record_preview(db, mode, media_rows, planned), "truncated": False,
        "eligible_record_ids": [r["record_id"] for r in (rows if mode == "record_only" else media_rows)],
        "strm_files": strm_files[:50], "strm_file_count": strm_file_count,
        "related_tasks": [{"id": int(t.id), "taskname": str(t.taskname), "enabled": bool(t.enabled), "savepath": str(t.savepath or "")} for t in related_tasks],
        "blocked_by_protection": bool(protected_conflicts), "protected_conflicts": protected_conflicts,
        "exceeds_batch_limit": exceeds_batch, "max_batch": delete_protection.MAX_DELETE_BATCH,
        "dir_count": 0, "recursive_file_count": rec_files, "recursive_total_bytes": rec_bytes, "has_non_empty_dir": False,
        **safety, "warnings": warnings,
    }


def successful_rows(rows, local, cloud, errors):
    selected = [r for r in rows if r in local or (r.get("storage_kind") == "cloud"
        and norm_cloud_path(r["target_path"]) in cloud.get(r.get("account_id"), set()))]
    if len(selected) < len(rows) and not errors:
        errors.append("部分文件未确认删除，已保留相关记录")
    return selected


def execute_thorough_delete(
    db: Session,
    *,
    record_ids: list[str],
    mode: str = "record_only", preview_token: str | None = None,
    pause_related_tasks: bool = True,
    allow_permanent_delete: bool = False,
    deleted_by: str = "",
    defer_media_sync: bool = False,
) -> dict[str, Any]:
    """执行三档删除（record_only / record_and_media / thorough）。"""
    from app.services import delete_protection

    if mode not in ("record_only", "record_and_media", "thorough"):
        raise bad_request("VALIDATION_ERROR", f"不支持的删除档位：{mode}")
    loaded = manifest.loaded_plans(db) if preview_token is None and mode != "record_only" else {}
    rows = _resolve_records_by_ids(db, record_ids)
    if not rows:
        raise not_found("ORGANIZE_RECORD_NOT_FOUND", "未找到选中的整理记录")
    if loaded and manifest.matches_loaded_cloud_plans(db, loaded, rows):
        preview_token = manifest.record_digest(mode, rows, {row["account_id"]: [] for row in rows})

    deleted_records, deleted_cloud, deleted_local, deleted_strm, cache_evicted = 0, 0, 0, 0, 0
    instant_strm_applied, instant_needs_full_rebuild, media_refresh_triggered = False, False, False
    paused_tasks: list[str] = []
    errors: list[str] = []
    succeeded_local_rows: list[dict[str, Any]] = []

    if mode in ("record_and_media", "thorough"):
        from app.services.account_write_coordinator import acquire_account_write
        rows, local, contexts = prepare_media_delete(db, rows, errors, allow_permanent_delete, mode=mode, preview_token=preview_token)
        succeeded_local_rows = delete_local_media(local, errors, acquire_account_write, db.get_bind())
        deleted_local = len(succeeded_local_rows)
        confirmed = {}
        for acc_id, ctx in contexts.items():
            io = delete_protection.run_cloud_delete_detached(ctx, deleted_by=deleted_by, reason="清理整理记录")
            cres = delete_protection.finalize_cloud_delete_db(
                db, ctx=ctx, io_res=io, mode=mode, trigger_prefix="organize_records")
            if cres["succeeded_paths"]:
                from app.services import core_client
                from app.services.cache_freshness_coordinator import notify_mutation
                notify_mutation(cres["acc_snap"], [p.rsplit("/", 1)[0] or "/" for p in cres["succeeded_paths"]],
                                write_through_done=not cres["errors"], invalidate_adapter_cache=True,
                                source=f"organize_records:delete_{mode}")
                core_client.notify_cas_source_lifecycle_change(event="delete", account_id=acc_id, rel_paths=cres["succeeded_paths"])
            deleted_cloud += int(cres["trashed_count"])
            cache_evicted += int(cres["cache_evicted"])
            deleted_strm += int(cres["deleted_strm"])
            instant_strm_applied = instant_strm_applied or bool(cres["instant_strm_applied"])
            instant_needs_full_rebuild = instant_needs_full_rebuild or bool(cres["instant_needs_full_rebuild"])
            media_refresh_triggered = media_refresh_triggered or bool(cres["media_refresh_triggered"])
            errors.extend(cres["errors"])
            confirmed[acc_id] = set(cres.get("succeeded_paths") or (cres.get("mutation") or {}).get("removed_paths", []))
        rows = successful_rows(rows, succeeded_local_rows, confirmed, errors)

    if mode == "thorough":
        if pause_related_tasks:
            for task in _find_related_drama_tasks(db, rows):
                if task.enabled:
                    task.enabled = False
                    paused_tasks.append(str(task.taskname))

    deleted_records = delete_history_rows(db, rows, mode)

    operation_logs.write_operation_log(
        db, module="organize_records", action=f"delete_{mode}", status=("partial" if rows else "failed") if errors else "success",
        trigger="manual", target_type="organize_records", target_id=",".join(record_ids[:5]), target_name=f"{len(rows)} 条记录",
        summary=f"三档删除({mode})：清记录 {deleted_records}、云盘 {deleted_cloud}、本地 {deleted_local}、STRM {deleted_strm}、暂停追剧 {len(paused_tasks)}",
        detail={"mode": mode, "deleted_records": deleted_records, "deleted_cloud": deleted_cloud, "deleted_local": deleted_local, "deleted_strm": deleted_strm, "cache_evicted": cache_evicted, "paused_tasks": paused_tasks, "errors": errors},
    )
    db.flush()
    pending_sync: dict[str, Any] | None = None
    if mode in ("record_and_media", "thorough") and (deleted_cloud > 0 or deleted_local > 0 or deleted_strm > 0):
        from app.services.storage_mutation_bus import emit_simple_mutation
        groups = {**confirmed, None: [r["target_path"] for r in succeeded_local_rows]}
        for aid, paths in groups.items():
            if not paths:
                continue
            pending_sync = dict(storage_kind="cloud" if aid else "local", account_id=aid,
                                removed_paths=list(paths), trigger=f"organize_records.delete_{mode}",
                                rebuild_strm=False, refresh_media=True)
            emit_simple_mutation(source=pending_sync["trigger"], ops=["delete"], paths=list(paths),
                                 storage_kind=pending_sync["storage_kind"], account_id=aid or 0,
                                 rebuild_strm=False, refresh_media=False)
            if not defer_media_sync or len([v for v in groups.values() if v]) > 1:
                sync_after_storage_mutation(db, **pending_sync)
                pending_sync = None
    out: dict[str, Any] = {
        "ok": len(errors) == 0, "mode": mode, "deleted_records": deleted_records, "deleted_cloud": deleted_cloud,
        "deleted_local": deleted_local, "deleted_strm": deleted_strm, "cache_evicted": cache_evicted,
        "paused_tasks": paused_tasks, "errors": errors,
    }
    if defer_media_sync and pending_sync is not None:
        out["_media_sync_payload"] = pending_sync
    return out


def _apply_episode_offset_expr(episode: int | None, expr: str | None) -> int | None:
    if episode is None:
        return None
    raw = str(expr or "").strip().upper().replace(" ", "")
    if not raw:
        return episode
    # 支持纯整数偏移（-10 / +2 / 3）或简单算式（EP*2 / EP-12 / EP+10）
    if re.fullmatch(r"[+-]?\d+", raw):
        return max(1, int(episode) + int(raw))
    m_mul = re.fullmatch(r"EP\*(\d+)(?:([+-]\d+))?", raw)
    if m_mul:
        val = int(episode) * int(m_mul.group(1)) + int(m_mul.group(2) or 0)
        return max(1, val)
    m_add = re.fullmatch(r"EP([+-]\d+)", raw)
    if m_add:
        return max(1, int(episode) + int(m_add.group(1)))
    return episode


def _manual_pins(payload):
    # 人工逐条确认/微调季集覆写映射（按规范化 origin_path 索引，支持手动整理预览中一键采纳或手填 S/E）
    item_overrides_map: dict[str, dict[str, Any]] = {}
    for raw_ov in list(payload.get("item_overrides") or []):
        if not isinstance(raw_ov, dict):
            continue
        ov_path = _norm_path(raw_ov.get("origin_path") or "")
        if not ov_path:
            continue
        ov_s_raw = raw_ov.get("season")
        ov_e_raw = raw_ov.get("episode")
        try:
            ov_s = int(ov_s_raw) if ov_s_raw not in (None, "") else None
            ov_e = int(ov_e_raw) if ov_e_raw not in (None, "") else None
        except (TypeError, ValueError) as exc:
            logger.debug("skip invalid manual item_override for %s: %s", ov_path, exc)
            continue
        if ov_s is not None and not (0 <= ov_s <= 99):
            continue
        if ov_e is not None and not (1 <= ov_e <= 9999):
            continue
        item_overrides_map[ov_path] = {
            "confirm": bool(raw_ov.get("confirm", True)),
            "season": ov_s,
            "episode": ov_e,
        }

    return item_overrides_map


def _manual_rows(db, payload, items_in, action, target_root, plan_warnings, templates, magic_regex_map,
                 orders, item_overrides_map):
    from app.services import manual_organize_ops

    media_type_override = str(payload.get("media_type") or "").strip().lower()
    title_override = str(payload.get("title") or "").strip()
    year_override = payload.get("year")
    season_override = payload.get("season")
    episode_override = payload.get("episode")
    episode_offset_expr = str(payload.get("episode_offset") or "").strip()
    part_override = str(payload.get("part") or "").strip()
    version_override = str(payload.get("version_tag") or "").strip()
    tmdb_id_override = payload.get("tmdb_id")
    category_override = str(payload.get("category") or "").strip()
    from app.services.monitor_organize import episode_seq as _ep_seq

    exclude_keywords = _ep_seq.normalize_exclude_keywords(payload.get("exclude_keywords"))
    classify_by_type = bool(payload.get("classify_by_type", False))
    classify_by_category = bool(payload.get("classify_by_category", False))
    planned: list[dict[str, Any]] = []
    folder_name_map: dict[int, str] = {}
    eff_category_by_idx: dict[int, str] = {}

    for idx, raw_item in enumerate(items_in):
        origin_path = _norm_path(raw_item.get("path") or raw_item.get("origin_path") or "")
        origin_name = str(
            raw_item.get("name")
            or raw_item.get("origin_name")
            or (origin_path.rsplit("/", 1)[-1] if origin_path else "")
        ).strip()
        if not origin_name:
            continue
        parent_dir = origin_path.rsplit("/", 1)[0] if "/" in origin_path else ""
        ext = os.path.splitext(origin_name)[1] or ".mkv"

        parsed = identify.parse_media_name(origin_name, parent_dir=parent_dir)
        eff_mt = media_type_override if media_type_override in ("movie", "tv") else (parsed.media_type or "tv")
        eff_title = title_override or parsed.title or os.path.splitext(origin_name)[0]
        eff_year = int(year_override) if year_override not in (None, "") else parsed.year
        eff_season = (
            int(season_override)
            if (eff_mt == "tv" and season_override not in (None, ""))
            else (parsed.season if eff_mt == "tv" else None)
        )
        if eff_mt == "tv" and eff_season is None:
            eff_season = 1

        orig_ep = parsed.episode
        if eff_mt == "tv":
            if episode_override not in (None, "") and len(items_in) == 1:
                eff_ep = int(episode_override)
            elif episode_override not in (None, "") and len(items_in) > 1:
                eff_ep = int(episode_override) + idx
            else:
                eff_ep = _apply_episode_offset_expr(orig_ep, episode_offset_expr)
        else:
            eff_ep = None

        order = orders[idx] if eff_mt == "tv" else episode_groups.EpisodeOrder()
        order_error = order.error
        if order.notice and order.notice not in plan_warnings:
            plan_warnings.append(order.notice)
        if order.mode != "aired" and not order_error:
            pin = item_overrides_map.get(origin_path) or {}
            mapped = order.slot(pin.get("season") or eff_season, pin.get("episode") or eff_ep,
                                pinned=bool(pin.get("episode") or episode_override))
            if mapped:
                eff_season, eff_ep = mapped
            else:
                order_error = "needs_confirm: unmatched group episode"
        tags: list[str] = []
        eff_part = part_override or parsed.part
        eff_ver = version_override or parsed.version_tag
        if eff_ver:
            tags.append(eff_ver)
        if eff_part:
            tags.append(eff_part)

        eff_cat = manual_organize_ops.derive_manual_category(
            db,
            media_type=eff_mt,
            tmdb_id=int(tmdb_id_override) if tmdb_id_override not in (None, "") else None,
            explicit_category=category_override,
            classify_by_type=classify_by_type,
            classify_by_category=classify_by_category,
            target_root=target_root,
            origin_path=origin_path,
        )

        plan = naming.build_name_plan(
            media_type=eff_mt,
            title=eff_title,
            year=eff_year,
            season=eff_season,
            episode=eff_ep,
            ext=ext,
            category=eff_cat,
            tmdb_id=tmdb_id_override,
            templates=templates,
            suffix_tags=tags,
            part=eff_part,
            variant=eff_ver,
            origin_name=origin_name,
            magic_regex_map=magic_regex_map,
        )

        dst_dir = manual_organize_ops.resolve_manual_target_dir(
            target_root=target_root,
            category=eff_cat,
            folder_name=plan.folder_name,
            season_folder=plan.season_folder,
            media_type=eff_mt,
            action=action,
            parent_dir=parent_dir,
        )
        dst_path = _join_path(dst_dir, plan.file_name)

        cur_idx = len(planned)
        folder_name_map[cur_idx] = plan.folder_name
        eff_category_by_idx[cur_idx] = eff_cat
        hit_exclude_kw = _ep_seq.match_exclude_keyword(origin_name, exclude_keywords) if exclude_keywords else None
        if hit_exclude_kw:
            row_target_dir = parent_dir or "/"
            row_target_name = origin_name
            row_target_path = origin_path
            row_excluded = True
            row_excluded_reason = f"命中任务排除关键词「{hit_exclude_kw}」跳过"
        else:
            row_target_dir = dst_dir
            row_target_name = plan.file_name
            row_target_path = dst_path
            row_excluded = False
            row_excluded_reason = ""
        planned.append(
            {
                "fid": str(raw_item.get("fid") or ""),
                "record_id": str(raw_item.get("record_id") or ""),
                "origin_name": origin_name,
                "origin_path": origin_path,
                "target_dir": row_target_dir,
                "target_name": row_target_name,
                "target_path": row_target_path,
                "media_type": eff_mt,
                "title": eff_title,
                "year": eff_year,
                "season": eff_season,
                "orig_episode": orig_ep, "tmdb_id": tmdb_id_override,
                "episode_order_mode": order.mode, "episode_group_id": order.group_id,
                "needs_confirm": bool(order_error), "match_reason": order_error, "episode_order_error": order_error,
                "episode": eff_ep,
                "category": eff_cat,
                "excluded": row_excluded,
                "excluded_reason": row_excluded_reason,
                "conflict": False,
                "conflict_reason": "",
            }
        )

    return planned, folder_name_map, eff_category_by_idx


def _compute_manual_organize_plan(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    """全站共用「手动整理」纯规划计算（支持单条、批量、文件夹递归展开、模板/综艺覆写、自动识别云端 vs 本地）。"""
    from app.services import manual_organize_ops

    raw_items_in = list(payload.get("items") or [])
    if not raw_items_in:
        raise bad_request("VALIDATION_ERROR", "至少需要 1 个待整理文件或文件夹")

    storage_kind = str(payload.get("storage_kind") or "cloud").strip().lower()
    if storage_kind not in ("cloud", "local"):
        storage_kind = "cloud"
    action = str(payload.get("action") or "auto").strip().lower()
    raw_target_root = str(payload.get("target_root") or "").strip()
    if storage_kind == "cloud" and re.match(r"^[A-Za-z]:[\\/]", raw_target_root):
        raise bad_request("VALIDATION_ERROR", "云盘整理的目的路径不能填写本地磁盘盘符路径，请选择当前云盘内目录")
    target_root = _norm_path(raw_target_root)
    plan_warnings: list[str] = []
    if storage_kind == "cloud" and target_root and re.match(
        r"^/(?:vol\d+|mnt|media/strm|home|Users|app|var|etc|tmp|opt|srv|root)(?:/|$)",
        target_root,
        re.I,
    ):
        plan_warnings.append(
            f"目的路径「{target_root}」疑似宿主机/本地路径：当前仅在云盘账号内移动，执行后会在云盘内创建同名目录而不会写入本地磁盘。"
        )
    tmdb_id_override = payload.get("tmdb_id")
    naming_preset = str(payload.get("naming_preset") or "global").strip().lower()
    custom_tv_template = str(payload.get("custom_tv_template") or "").strip()
    custom_movie_template = str(payload.get("custom_movie_template") or "").strip()
    magic_regex_key = str(payload.get("magic_regex_key") or "").strip()
    variety_mode = str(payload.get("variety_mode") or "global").strip().lower()
    variety_extra_policy = str(payload.get("variety_extra_policy") or "").strip().lower()
    raw_skip_unmatched = payload.get("tmdb_season_skip_unmatched", False)
    if not isinstance(raw_skip_unmatched, bool):
        raise bad_request("VALIDATION_ERROR", "tmdb_season_skip_unmatched 必须为布尔值")
    tmdb_season_skip_unmatched = raw_skip_unmatched
    min_file_size_mb = float(payload.get("min_file_size_mb") or 0.0)

    items_in, expand_meta = manual_organize_ops.expand_manual_items(
        db,
        storage_kind=storage_kind,
        account_id=payload.get("account_id"),
        account_name=str(payload.get("account_name") or ""),
        items=raw_items_in,
        min_file_size_mb=min_file_size_mb,
    )
    if not items_in:
        hint = (
            f"目录展开后无满足体积要求（≥{min_file_size_mb:g} MB）的视频文件"
            if expand_meta.get("filtered_small_count")
            else "选中的文件夹或条目下未找到可整理的视频文件"
        )
        raise bad_request("VALIDATION_ERROR", hint)

    templates, magic_regex_map = manual_organize_ops.resolve_manual_templates(
        db,
        naming_preset=naming_preset,
        custom_tv_template=custom_tv_template,
        custom_movie_template=custom_movie_template,
        magic_regex_key=magic_regex_key,
    )
    orders = episode_groups.manual_orders(db, payload, items_in)
    item_overrides_map = _manual_pins(payload)
    planned, folder_name_map, eff_category_by_idx = _manual_rows(
        db, payload, items_in, action, target_root, plan_warnings, templates, magic_regex_map, orders, item_overrides_map)
    # 综艺/TMDB全季整组编集覆写（date_seq / slot / tmdb_season / keep_name + 加更/先导去向）
    if variety_mode in ("date_seq", "slot", "tmdb_season", "keep_name") and planned:
        first_cat = eff_category_by_idx.get(0, "")
        manual_organize_ops.apply_variety_batch_overrides(
            db,
            planned,
            variety_mode=variety_mode,
            variety_extra_policy=variety_extra_policy,
            target_root=target_root,
            action=action,
            category_str=first_cat,
            folder_name_map=folder_name_map,
            tv_template=templates.tv_file,
            tmdb_id_override=int(tmdb_id_override) if tmdb_id_override not in (None, "") else None,
            plan_warnings=plan_warnings,
            item_overrides_map=item_overrides_map,
            tmdb_season_skip_unmatched=tmdb_season_skip_unmatched,
        )

    for row in planned:
        if row.get("episode_order_error"):
            row.update(target_name="", target_dir="", target_path="")
    # 最终统一碰撞检测（确保综艺/TMDB全季覆写后的路径也做撞名校验）
    seen_targets: set[str] = set()
    for row in planned:
        if row.get("excluded") or row.get("needs_confirm"):
            continue
        dst_path = row["target_path"]
        origin_path = row["origin_path"]
        conflict = False
        conflict_reason = ""
        if dst_path.lower() in seen_targets:
            conflict = True
            conflict_reason = "本批次目标路径撞名"
        elif storage_kind == "local" and dst_path != origin_path:
            try:
                validate_local_organize_path(dst_path, field_name="target_path")
                dst_exists = os.path.lexists(dst_path)
            except (ValueError, OSError, RuntimeError):
                conflict = True
                conflict_reason = "目标目录不在允许范围内，已跳过"
                dst_exists = False
            if dst_exists:
                conflict = True
                conflict_reason = "目标位置已存在同名文件"
        seen_targets.add(dst_path.lower())
        row["conflict"] = conflict
        row["conflict_reason"] = conflict_reason

    return {
        "storage_kind": storage_kind,
        "action": action,
        "total": len(planned),
        "conflict_count": sum(1 for x in planned if x["conflict"]),
        "excluded_count": sum(1 for x in planned if x.get("excluded")),
        "needs_confirm_count": sum(1 for x in planned if x.get("needs_confirm")),
        "expanded_dir_count": int(expand_meta.get("expanded_dir_count") or 0),
        "filtered_small_count": int(expand_meta.get("filtered_small_count") or 0),
        "truncated": bool(expand_meta.get("truncated")),
        "recommend_async": len(planned) > manual_organize_ops.AUTO_ASYNC_THRESHOLD,
        "warnings": plan_warnings,
        "items": planned,
    }


def preview_manual_organize(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    return _compute_manual_organize_plan(db, payload)


def apply_manual_organize(
    db: Session,
    payload: dict[str, Any],
    *,
    actor: str = "",
    defer_media_sync: bool = False,
    progress_cb: Any = None,
    cancel_event: Any = None,
) -> dict[str, Any]:
    """执行全站统一「手动整理」（v2.42.0 接入统一账号/目录写协调锁，避免与监控整理/重整/追剧并发踩踏）。"""
    from app.services.account_write_coordinator import acquire_account_write, normalize_account_key

    plan_res = _compute_manual_organize_plan(db, payload)
    storage_kind = plan_res["storage_kind"]
    acc_row: DriveAccount | None = None
    acc_name_raw = str(payload.get("account_name") or "").strip()
    if storage_kind == "cloud":
        if payload.get("account_id"):
            acc_row = db.get(DriveAccount, int(payload["account_id"]))
        elif acc_name_raw:
            acc_row = db.execute(select(DriveAccount).where(DriveAccount.name == acc_name_raw)).scalar_one_or_none()
        if acc_row is not None and not acc_name_raw:
            acc_name_raw = str(acc_row.name or "").strip()
    write_key = normalize_account_key(acc_name_raw, is_local=(storage_kind != "cloud"))
    target_root_raw = _norm_path(payload.get("target_root") or "")
    src_roots = list(
        dict.fromkeys(
            _norm_path(os.path.dirname(str(it.get("origin_path") or "")))
            for it in (plan_res.get("items") or [])
            if it.get("origin_path")
        )
    )
    write_paths = [p for p in ([target_root_raw] + src_roots) if p] or ["/"]
    from contextlib import nullcontext
    from app.services.cache_freshness_coordinator import track_mutation

    mutation_ctx = (
        track_mutation(
            acc_row,
            write_paths,
            write_through_done=False,
            invalidate_adapter_cache=True,
            source=f"manual_organize:{actor or 'user'}",
        )
        if (storage_kind == "cloud" and acc_row is not None)
        else nullcontext()
    )
    with mutation_ctx:
        with acquire_account_write(
            write_key,
            paths=write_paths,
            owner=f"manual_organize:{actor or 'user'}",
            wait_seconds=120.0,
        ):
            return _apply_manual_organize_locked(
                db,
                payload,
                plan_res=plan_res,
                actor=actor,
                defer_media_sync=defer_media_sync,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
            )


def _collect_cleanup_protected_roots(
    db: Session,
    *,
    storage_kind: str,
    account_id: int | None,
    account_name: str,
    explicit_source_root: str,
    target_root: str,
) -> list[str]:
    """v2.42.1 (Major-2): 汇总手动整理后空目录清理的受保护根边界（严禁删掉任何受保护根自身）。"""
    protected: list[str] = []
    seen: set[str] = set()

    def _add(raw: Any) -> None:
        val = str(raw or "").strip()
        if not val:
            return
        if storage_kind == "local":
            try:
                norm = str(Path(val).resolve())
            except OSError as exc:
                logger.debug("cleanup protected root resolve skipped path=%s: %s", val, exc)
                return
        else:
            norm = "/" + val.replace("\\", "/").strip("/")
            if norm == "/":
                return
        if norm not in seen:
            seen.add(norm)
            protected.append(norm)

    _add(explicit_source_root)
    _add(target_root)

    if storage_kind == "local":
        from app.core.net_safety import get_allowed_local_roots
        from app.services.file_manager import collect_authorized_local_roots

        for item in collect_authorized_local_roots(db):
            _add(item.get("path"))
        for p in get_allowed_local_roots():
            _add(str(p))
    else:
        if account_name:
            for src in db.execute(
                select(MonitorSource).where(MonitorSource.account_name == account_name)
            ).scalars().all():
                _add(src.dir_path)
        acc = db.get(DriveAccount, int(account_id)) if account_id else None
        if acc is not None and getattr(acc, "config_json", None):
            try:
                import json as _json

                cfg = _json.loads(str(acc.config_json or "{}"))
                if isinstance(cfg, dict):
                    _add(cfg.get("default_transfer_dir"))
                    _add(cfg.get("default_library_root"))
            except Exception as exc:
                logger.debug("manual_organize parse account default dirs skipped: %s", exc)
    return protected


def _cleanup_manual_organize_empty_dirs(
    db: Session,
    *,
    adapter: Any,
    storage_kind: str,
    account_id: int | None,
    account_name: str,
    explicit_source_root: str,
    target_root: str,
    moved_src_dirs: list[str],
) -> list[str]:
    """按受保护边界自底向上安全清理手动整理搬空的子目录。"""
    if not moved_src_dirs:
        return []
    is_local = storage_kind == "local"
    protected_roots = _collect_cleanup_protected_roots(
        db,
        storage_kind=storage_kind,
        account_id=account_id,
        account_name=account_name,
        explicit_source_root=explicit_source_root,
        target_root=target_root,
    )
    # 按每个搬空源目录匹配其最深层受保护根（严禁删除受保护根本身，含嵌套受保护根）
    protected_set = set(protected_roots)
    by_root: dict[str, list[str]] = {}
    for raw_dir in moved_src_dirs:
        if is_local:
            try:
                cand = str(Path(raw_dir).resolve())
            except OSError as exc:
                logger.debug("cleanup moved_src_dir resolve skipped path=%s: %s", raw_dir, exc)
                continue
            # 若自身就是受保护根（即便嵌套在更外层受保护根内），绝不删除
            if cand in protected_set:
                continue
            matched = [r for r in protected_roots if applier._path_inside(cand, r, local=True)]
            if not matched:
                # 严禁回退到 Path(cand).parent（否则会把授权根目录本身删掉）
                continue
            deepest = max(matched, key=lambda r: len(Path(r).parts))
            by_root.setdefault(deepest, []).append(cand)
        else:
            cand = "/" + str(raw_dir or "").replace("\\", "/").strip("/")
            if cand == "/":
                continue
            # 若自身就是受保护根，绝不删除
            if cand in protected_set:
                continue
            matched = [r for r in protected_roots if applier._path_inside(cand, r, local=False)]
            if matched:
                deepest = max(matched, key=lambda r: (r.count("/"), len(r)))
                by_root.setdefault(deepest, []).append(cand)
            else:
                # 未命中已登记根目录时，以一级顶层目录为受保护边界（仅清理 depth >= 2 的子目录，绝不删一级根与 /）
                segs = [s for s in cand.strip("/").split("/") if s]
                if len(segs) >= 2:
                    top_root = f"/{segs[0]}"
                    by_root.setdefault(top_root, []).append(cand)

    cleaned: list[str] = []
    for root_bound, dirs in by_root.items():
        cleaned.extend(
            applier.clean_empty_dirs(
                adapter,
                source_root=root_bound,
                dir_paths=dirs,
                local=is_local,
                clean_sidecar_only=False,
            )
        )
    return cleaned


def move_manual_file(adapter, item, action, cache):
    from app.services.trash_verification import checked
    origin, target = item["origin_path"], item["target_dir"]
    fid = str(item.get("fid") or "")
    if not fid or fid.startswith("olp:"):
        fid = applier.resolve_fid_with_fallback(adapter, origin)
    if not fid:
        raise ValueError("未确认云盘源文件")
    origin_dir = origin.rsplit("/", 1)[0] or "/"
    need_move = action != "rename" and target != origin_dir
    current = fid
    if need_move:
        if getattr(adapter, "supports_move", True) is False:
            raise ValueError("该网盘不支持移动，请改用仅重命名或转存直落")
        dest = applier.ensure_dir_path(adapter, target, cache)
        if not dest:
            raise ValueError("无法创建目标目录")
        names = {applier._entry_name(e) for e in applier._list_entries(adapter, dest, strict=True)}
        if names.intersection((item["origin_name"], item["target_name"])):
            raise ValueError("目标目录已有同名文件")
        response = checked(adapter.move_files([fid], dest))
        current = applier.derive_moved_fid(fid, applier.norm_join(target, item["origin_name"]), response)
    if item["target_name"] != item["origin_name"]:
        response = checked(adapter.rename(current, item["target_name"]))
        current = applier._derive_renamed_fid(current, item["target_name"], response.get("data"))
    return fid, current, origin_dir, need_move


def _apply_manual_files(plan_res, action, adapter, storage_kind, progress_cb, cancel_event, target_root=None):
    succeeded = 0
    skipped = 0
    failed = 0
    stopped = False
    results: list[dict[str, Any]] = []
    moves_log: list[dict[str, Any]] = []

    touched_cloud_paths, touched_local_paths = [], []
    cloud_dir_cache: dict[str, str] = {}
    sidecar_source_entries_cache: dict[str, list[dict[str, Any]]] = {}
    moved_src_dirs: list[str] = []
    sidecars_moved, total_items = 0, len(plan_res["items"])

    for idx, item in enumerate(plan_res["items"]):
        if cancel_event is not None and cancel_event.is_set():
            stopped = True
            break
        if callable(progress_cb):
            try:
                progress_cb(idx, total_items, str(item.get("origin_name") or ""))
            except Exception as cb_exc:
                logger.debug("manual_organize progress_cb warning: %s", cb_exc)

        if item.get("excluded"):
            skipped += 1
            results.append({**item, "status": "skipped", "message": item.get("excluded_reason") or "按规则跳过"})
            continue
        if item.get("needs_confirm"):
            skipped += 1
            results.append({**item, "status": "skipped", "message": f"待确认已保护跳过：{item.get('match_reason') or '置信度不足'}"})
            continue
        if item["conflict"]:
            skipped += 1
            results.append({**item, "status": "skipped", "message": item["conflict_reason"]})
            continue
        if item["origin_path"] == item["target_path"]:
            skipped += 1
            results.append({**item, "status": "skipped", "message": "目标与原路径一致，无需变更"})
            continue

        if storage_kind == "local":
            try:
                src_p, dst_p = Path(item["origin_path"]), Path(item["target_path"])
                eff_act = "move" if action in ("auto", "move", "rename") else action
                root = target_root if target_root and action != "rename" else None
                original, identity = applier.apply_local_file(src_p, dst_p, eff_act, root=root)
                moves_log.append({
                    "fid": "", "origin_path": item["origin_path"], "origin_name": item["origin_name"],
                    "target_path": item["target_path"], "target_name": item["target_name"], "eff_action": eff_act,
                    "target_identity": identity, "origin_identity": original,
                })
                if eff_act == "move" and src_p.parent != dst_p.parent:
                    moved_src_dirs.append(str(src_p.parent))
                touched_local_paths.extend([item["origin_path"], item["target_path"]])
                succeeded += 1
                results.append({**item, "status": "success", "message": "本地整理完成"})
                try:
                    subtitles = applier.move_companion_sidecars_local(
                        source_dir=str(src_p.parent), target_dir=str(dst_p.parent), video_origin_name=item["origin_name"],
                        video_target_name=item["target_name"], eff_action=eff_act)
                    sidecars_moved += sum(o.status == "applied" for o in subtitles)
                except Exception as exc:
                    logger.warning("视频已整理，字幕整理失败 %s：%s", src_p, exc)
            except FileExistsError:
                skipped += 1
                results.append({**item, "status": "skipped", "message": "目标位置已有同名文件，已跳过"})
            except Exception as exc:
                failed += 1
                results.append({**item, "status": "failed", "message": str(exc)})
        else:
            try:
                fid, final_fid, origin_dir, need_move = move_manual_file(adapter, item, action, cloud_dir_cache)
                try:
                    sub_outcomes = applier.move_companion_sidecars(
                        adapter,
                        source_dir=origin_dir,
                        video_origin_name=item["origin_name"],
                        video_target_name=item["target_name"],
                        rel_dir="",
                        target_root=item["target_dir"] if need_move else origin_dir,
                        conflict_policy="skip",
                        dir_cache=cloud_dir_cache,
                        in_place=not need_move,
                        source_entries_cache=sidecar_source_entries_cache,
                    )
                    sidecars_moved += sum(1 for o in sub_outcomes if o.status == "applied")
                except Exception as sub_exc:
                    logger.warning("manual_organize cloud sidecar sync warning path=%s: %s", item["origin_path"], sub_exc)
                if need_move:
                    moved_src_dirs.append(origin_dir)
                touched_cloud_paths.extend([item["origin_path"], item["target_path"]])
                succeeded += 1
                moves_log.append(
                    {
                        "fid": str(final_fid), "previous_fid": str(fid),
                        "origin_path": item["origin_path"],
                        "origin_name": item["origin_name"],
                        "target_path": item["target_path"],
                        "target_name": item["target_name"],
                        "eff_action": "rename" if action == "rename" else "move",
                    }
                )
                results.append({**item, "fid": final_fid, "previous_fid": fid, "status": "success", "message": "云端整理完成"})
            except Exception as exc:
                failed += 1
                results.append({**item, "status": "failed", "message": str(exc)})

    return (results, moves_log, touched_cloud_paths, touched_local_paths, moved_src_dirs, sidecars_moved,
            succeeded, skipped, failed, stopped)


def _manual_mutation_paths(storage_kind: str, touched: list[str]) -> list[str]:
    if storage_kind != "cloud":
        return touched[:64]
    # 云盘这里只失效了旧行，源目录和目标目录都需要重新列举。
    return list(dict.fromkeys(p.rsplit("/", 1)[0] or "/" for p in touched if p))


def _apply_manual_organize_locked(
    db: Session,
    payload: dict[str, Any],
    *,
    plan_res: dict[str, Any],
    actor: str = "",
    defer_media_sync: bool = False,
    progress_cb: Any = None,
    cancel_event: Any = None,
) -> dict[str, Any]:
    storage_kind = plan_res["storage_kind"]
    action = str(payload.get("action") or "auto").strip().lower()
    account_id = payload.get("account_id")
    account_name = str(payload.get("account_name") or "").strip()
    target_root = _norm_path(payload.get("target_root") or "")

    # 可选同步保存为全局片名纠正规则并联动纠偏本地学习别名与 identify_cache
    from app.services.monitor_organize.learned_aliases import persist_manual_organize_word_and_reconcile

    adapter = None
    resolved_acc_id: int | None = int(account_id) if account_id else None
    resolved_acc_name: str = account_name
    acc_dt = ""
    if storage_kind == "cloud":
        acc = db.get(DriveAccount, resolved_acc_id) if resolved_acc_id else None
        if acc is None and account_name:
            acc = db.execute(select(DriveAccount).where(DriveAccount.name == account_name)).scalars().first()
        if acc is None:
            raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "未找到对应的云盘账号，无法执行云端手动整理")
        resolved_acc_id, resolved_acc_name = int(acc.id), str(acc.name or "")
        acc_dt = str(acc.drive_type or "")
        adapter, _ = resolve_write_adapter(db, resolved_acc_name, prefer_drive_type=acc_dt)

        from app.services.storage_mutation_bus import capture_moves, retire_moves
        original = capture_moves(db, resolved_acc_id, plan_res["items"])
    # Reject stale TV plans before touching files. The writer checks again in its own transaction.
    episode_groups.checked_manual_orders(db, payload, plan_res["items"])
    persist_manual_organize_word_and_reconcile(db, {**payload, "account_id": resolved_acc_id}, plan_res)
    (results, moves_log, touched_cloud_paths, touched_local_paths, moved_src_dirs, sidecars_moved,
     succeeded, skipped, failed, stopped) = _apply_manual_files(
        plan_res, action, adapter, storage_kind, progress_cb, cancel_event, target_root)
    total_items = len(plan_res["items"])
    cleaned_dirs: list[str] = []
    if moved_src_dirs and bool(payload.get("cleanup_empty_dirs", True)):
        try:
            cleaned_dirs = _cleanup_manual_organize_empty_dirs(
                db, adapter=adapter, storage_kind=storage_kind, account_id=resolved_acc_id,
                account_name=resolved_acc_name, explicit_source_root=str(payload.get("source_root") or "").strip(),
                target_root=target_root, moved_src_dirs=moved_src_dirs,
            )
        except Exception as clean_exc:
            logger.warning("manual_organize cleanup_empty_dirs warning: %s", clean_exc)

    if callable(progress_cb):
        try:
            progress_cb(succeeded + skipped + failed, total_items, "收尾中…")
        except Exception as cb_exc:
            logger.debug("manual_organize final progress_cb warning: %s", cb_exc)

    episode_groups.persist_manual_orders(db, payload, results)
    if succeeded > 0:
        try:
            from app.services.organize_records_query import resolve_superseded_failed_from_manual_results
            resolve_superseded_failed_from_manual_results(db, results)
        except Exception as res_exc:
            logger.debug("manual_organize resolve_superseded_failed_items skipped: %s", res_exc)
    mutation = {}
    if storage_kind == "cloud" and resolved_acc_id and touched_cloud_paths:
        from app.services.media_lineage.store import record_manual_moves
        record_manual_moves(db, resolved_acc_id, results)
        mutation = retire_moves(db, resolved_acc_id, moves_log, original)
        invalidate_lsdir_cache_for_paths(db, account_id=resolved_acc_id, paths=touched_cloud_paths)
        # v2.41.3: 清理目录缓存后提交，避免后续刮削/STRM/Emby 刷库等外部网络 I/O 期间持有写锁
        db.commit()

    # 本地整理完成且勾选「刮削元数据」时，当场补刮新落盘视频
    scrape_summary: dict[str, Any] | None = None
    if storage_kind == "local" and payload.get("scrape_nfo") and succeeded > 0:
        try:
            from app.services import manual_organize_ops

            new_paths = [str(m["target_path"]) for m in moves_log if m.get("target_path")]
            if new_paths:
                scrape_summary = manual_organize_ops.run_manual_scrape(
                    db,
                    storage_kind="local",
                    paths=new_paths, episode_orders={r["target_path"]: r for r in results if r.get("episode_group_id")},
                    media_type=str(payload.get("media_type") or "auto") or "auto",
                    tmdb_id=int(payload["tmdb_id"]) if payload.get("tmdb_id") not in (None, "") else None,
                    title=str(payload.get("title") or ""),
                    year=int(payload["year"]) if payload.get("year") not in (None, "") else None,
                    overwrite=True,
                    download_images=True,
                )
        except Exception as scrape_exc:
            logger.warning("manual_organize post-scrape failed: %s", scrape_exc)

    pending_sync: dict[str, Any] | None = None
    if succeeded > 0:
        all_touched = (
            touched_cloud_paths
            if storage_kind == "cloud"
            else (touched_local_paths or [str(it.get("target_path") or it.get("origin_path") or "") for it in results if it.get("status") == "success"])
        )
        pending_sync = {"storage_kind": storage_kind, "account_id": resolved_acc_id, "touched_paths": all_touched, "trigger": "organize_records.manual_organize", "rebuild_strm": (storage_kind == "cloud") and bool(payload.get("sync_strm", True)), "refresh_media": True}
        from app.services.storage_mutation_bus import emit_simple_mutation
        emit_simple_mutation(
            source=f"manual_organize:{storage_kind}", ops=["move", "rename"],
            paths=_manual_mutation_paths(storage_kind, all_touched), metadata=mutation,
            account_id=int(resolved_acc_id or 0), account_name=str(resolved_acc_name or ""),
            drive_type=acc_dt,
            storage_kind=storage_kind, write_through_done=storage_kind != "cloud",
            rebuild_strm=False, refresh_media=False,
        )
        if not defer_media_sync:
            sync_after_storage_mutation(db, **pending_sync)
    batch_id = operation_logs.write_operation_log(
        db, module="organize_records", action="manual_organize",
        status="stopped" if stopped else ("success" if failed == 0 else ("partial" if succeeded > 0 else "failed")),
        trigger="manual", target_type="manual_organize", target_id=str(resolved_acc_id or "local"),
        target_name=resolved_acc_name or f"{len(plan_res['items'])} 个文件",
        summary=f"手动整理（{storage_kind}/{action}）：成功 {succeeded} / 跳过 {skipped} / 失败 {failed}" + ("（已安全停止）" if stopped else ""),
        detail={"actor": actor, "storage_kind": storage_kind, "account_id": resolved_acc_id, "account_name": resolved_acc_name, "action": action, "target_root": target_root, "succeeded": succeeded, "skipped": skipped, "failed": failed, "stopped": stopped,
            "sidecars_moved": sidecars_moved,
            "cleaned_dirs": cleaned_dirs,
            "moves": moves_log[:500],
        },
    )
    db.flush()
    out: dict[str, Any] = {
        "ok": failed == 0,
        "batch_id": batch_id,
        "storage_kind": storage_kind,
        "action": action,
        "succeeded": succeeded,
        "skipped": skipped,
        "failed": failed,
        "stopped": stopped,
        "sidecars_moved": sidecars_moved,
        "cleaned_dirs": cleaned_dirs,
        "results": results,
    }
    if scrape_summary is not None:
        out["scrape"] = scrape_summary
    if succeeded > 0:
        try:
            from app.services.plugin_triggers import dispatch_organize_plugins

            plug_items = [
                {
                    "title": str(r.get("title") or ""),
                    "media_type": str(r.get("media_type") or ""),
                    "season": r.get("season"),
                    "episode": r.get("episode"),
                    "tmdb_id": r.get("tmdb_id"),
                    "source_path": str(r.get("origin_path") or r.get("source_path") or ""), "origin_path": str(r.get("origin_path") or r.get("source_path") or ""),
                    "dest_path": str(r.get("target_path") or r.get("dest_path") or ""), "target_path": str(r.get("target_path") or r.get("dest_path") or ""),
                    "size": int(r.get("size") or 0),
                }
                for r in results
                if isinstance(r, dict) and (r.get("status") == "success" or (r.get("ok") and not r.get("skipped")))
            ]
            plug_res = dispatch_organize_plugins(
                {
                    "event": "manual_organize_done",
                    "batch_id": batch_id, "storage_kind": storage_kind,
                    "account_name": resolved_acc_name or "", "target_root": target_root,
                    "applied_count": succeeded,
                    "failed_count": failed,
                    "items": plug_items[:100],
                },
                db=db,
            )
            if plug_res.get("ran"):
                out["organize_plugins"] = plug_res
        except Exception as plug_exc:
            logger.warning("手动整理后触发 organize 插件失败: %s", plug_exc)
    if defer_media_sync and pending_sync is not None:
        out["_media_sync_payload"] = pending_sync
    return out


def build_library_status_index(db: Session) -> dict[str, Any]:
    """v2.39.13 / v3.2.0: 供「影视发现」页交叉核对已入库（整理台账 + STRM 刮削库 + 云盘 [tmdb=xxx] 存量片库）与追更中徽标。"""
    from app.services.library_status_index import build_library_status_index_impl

    return build_library_status_index_impl(db, collect_unified_records=_collect_unified_records)
