"""v2.39.12: 全站统一「整理记录」总账 + 三档防复活彻底删除 + 全站复用「手动整理」引擎（零 DB 迁移）。

复用存量表：
- `monitor_organize_plan_items` + `monitor_organize_runs` + `monitor_organize_tasks` + `monitor_sources`（监控整理）
- `task_execution_files` + `tasks`（追剧转存明细）
- `drive_account_lsdir_cache`（删/改/移后立即定向清理缓存防幽灵复活）
"""

from __future__ import annotations

from datetime import datetime, timezone
import fnmatch
import logging
import os
from pathlib import Path
import re
import shutil
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.errors import bad_request, not_found
from app.core.net_safety import validate_local_organize_path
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

_DRIVE_TYPE_LABELS: dict[str, str] = {
    "quark": "夸克网盘",
    "115": "115网盘",
    "cloud189": "天翼云盘",
    "cloud139": "移动云盘",
    "aliyun": "阿里云盘",
    "uc": "UC网盘",
    "123pan": "123云盘",
    "guangya": "光鸭云盘",
    "local": "本地目录",
}


def _format_storage_label(is_local: bool, account_name: str, drive_type: str) -> str:
    if is_local:
        return "本地目录"
    if account_name.strip():
        return account_name.strip()
    dt = str(drive_type or "").strip().lower()
    if dt in _DRIVE_TYPE_LABELS:
        return _DRIVE_TYPE_LABELS[dt]
    if dt and dt != "cloud":
        return dt
    return "云盘"


def _to_utc_iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


def _norm_path(path: str | None) -> str:
    text = str(path or "").strip().replace("\\", "/")
    while "//" in text:
        text = text.replace("//", "/")
    if not text:
        return ""
    if not text.startswith("/") and not re.match(r"^[A-Za-z]:/", text):
        text = "/" + text
    return text.rstrip("/") or "/"


def _join_path(*parts: str | None) -> str:
    cleaned = [str(p or "").strip().replace("\\", "/").strip("/") for p in parts if str(p or "").strip()]
    if not cleaned:
        return ""
    raw = str(parts[0] or "").strip().replace("\\", "/")
    if re.match(r"^[A-Za-z]:/", raw):
        return "/".join(cleaned)
    return "/" + "/".join(cleaned)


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


def derive_identify_source(
    identify_stage: str | None,
    reason: str | None,
    *,
    is_override: bool = False,
    tmdb_id: int | None = None,
    error: str | None = None,
) -> str:
    """将整理记录归一为前端可展示的识别来源标签：ai_hit | ai_miss | manual | tmdb | rule。"""
    stage = str(identify_stage or "").strip().lower()
    rsn = "\n".join(part for part in (str(reason or "").strip(), str(error or "").strip()) if part)
    if is_override:
        return "manual"
    if stage == "ai" or "AI 命中" in rsn or "AI 兜底识别" in rsn:
        return "ai_hit"
    if "AI 未给出可信结果" in rsn or "AI 置信度不足" in rsn:
        return "ai_miss"
    if stage == "tmdb" or (tmdb_id is not None and int(tmdb_id) > 0 and stage in ("", "none")):
        return "tmdb"
    return "rule"


def _collect_unified_records(db: Session, *, limit_per_table: int = 1200) -> list[dict[str, Any]]:
    """聚合 `monitor_organize_plan_items` 与 `task_execution_files` 为统一时间倒序记录流。"""
    accounts_by_name = {
        str(a.name): a for a in db.execute(select(DriveAccount)).scalars().all() if getattr(a, "name", None)
    }
    sources_by_id = {int(s.id): s for s in db.execute(select(MonitorSource)).scalars().all()}
    mo_tasks_by_id = {int(t.id): t for t in db.execute(select(MonitorOrganizeTask)).scalars().all()}
    drama_tasks_by_id = {int(t.id): t for t in db.execute(select(Task)).scalars().all()}

    records: list[dict[str, Any]] = []

    # 1) 监控整理明细
    plan_items = (
        db.execute(
            select(MonitorOrganizePlanItem)
            .order_by(MonitorOrganizePlanItem.id.desc())
            .limit(limit_per_table)
        )
        .scalars()
        .all()
    )
    needed_run_ids = list({int(item.run_id) for item in plan_items if item.run_id is not None})
    runs_by_id: dict[int, MonitorOrganizeRun] = {}
    for offset in range(0, len(needed_run_ids), 500):
        chunk = needed_run_ids[offset : offset + 500]
        for r in db.execute(select(MonitorOrganizeRun).where(MonitorOrganizeRun.id.in_(chunk))).scalars().all():
            runs_by_id[int(r.id)] = r

    for item in plan_items:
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
        target_dir_full = (
            _join_path(target_root, item.target_dir)
            if (item.target_dir and target_root and not str(item.target_dir).startswith("/"))
            else _norm_path(item.target_dir or target_root)
        )
        target_full_path = _join_path(target_dir_full, item.target_name) if item.target_name else target_dir_full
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
                "fid": str(item.fid or ""),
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
    db: Session,
    *,
    q: str = "",
    storage: str = "all",
    account_name: str = "",
    source: str = "all",
    status: str = "all",
    identify_source: str = "all",
    group_by: str = "item",
    page: int = 1,
    page_size: int = 30,
) -> dict[str, Any]:
    """查询全站统一整理记录（支持通配符搜索、云盘/本地分栏、来源/状态/识别来源快筛、单条/按作品分组）。"""
    all_rows = _collect_unified_records(db)
    today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    counts = {
        "all": len(all_rows),
        "cloud": sum(1 for r in all_rows if r["storage_kind"] == "cloud"),
        "local": sum(1 for r in all_rows if r["storage_kind"] == "local"),
        "needs_confirm": sum(1 for r in all_rows if r["status"] == "needs_confirm"),
        "failed": sum(1 for r in all_rows if r["status"] == "failed"),
        "today": sum(1 for r in all_rows if str(r.get("created_at") or "").startswith(today_prefix)),
        "ai_fallback": sum(1 for r in all_rows if r.get("identify_source") in ("ai_hit", "ai_miss")),
        "ai_hit": sum(1 for r in all_rows if r.get("identify_source") == "ai_hit"),
        "ai_miss": sum(1 for r in all_rows if r.get("identify_source") == "ai_miss"),
    }
    accounts = sorted({r["account_name"] for r in all_rows if r.get("account_name")})

    filtered: list[dict[str, Any]] = []
    for r in all_rows:
        if storage in ("cloud", "local") and r["storage_kind"] != storage:
            continue
        if account_name and r["account_name"] != account_name:
            continue
        if source in ("drama", "monitor") and r["source_kind"] != source:
            continue
        if status == "today":
            if not str(r.get("created_at") or "").startswith(today_prefix):
                continue
        elif status in ("success", "needs_confirm", "failed", "skipped") and r["status"] != status:
            continue
        if identify_source == "ai":
            if r.get("identify_source") not in ("ai_hit", "ai_miss"):
                continue
        elif identify_source in ("ai_hit", "ai_miss", "tmdb", "rule", "manual"):
            if r.get("identify_source") != identify_source:
                continue
        if q and not _wildcard_match(
            q,
            r["title"],
            r["origin_name"],
            r["origin_path"],
            r["target_name"],
            r["target_path"],
            r["account_name"],
            r["task_name"],
        ):
            continue
        clean_row = {k: v for k, v in r.items() if not k.startswith("_")}
        filtered.append(clean_row)

    safe_page = max(1, int(page))
    safe_size = max(1, min(200, int(page_size)))

    if group_by == "work":
        buckets: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        for row in filtered:
            key_ident = f"tmdb:{row['tmdb_id']}" if row.get("tmdb_id") else f"title:{str(row['title']).strip().lower()}"
            wkey = f"{row['storage_kind']}|{row['account_name']}|{key_ident}"
            if wkey not in buckets:
                order.append(wkey)
                buckets[wkey] = {
                    "work_key": wkey,
                    "title": row["title"],
                    "year": row["year"],
                    "tmdb_id": row["tmdb_id"],
                    "media_type": row["media_type"],
                    "category": row["category"],
                    "storage_kind": row["storage_kind"],
                    "storage_label": row["storage_label"],
                    "account_name": row["account_name"],
                    "drive_type": row["drive_type"],
                    "item_count": 0,
                    "total_size": 0,
                    "needs_confirm_count": 0,
                    "failed_count": 0,
                    "ai_hit_count": 0,
                    "ai_miss_count": 0,
                    "identify_sources": [],
                    "latest_at": row["created_at"],
                    "source_labels": [],
                    "record_ids": [],
                    "target_dir": row["target_dir"],
                    "sample_items": [],
                }
            g = buckets[wkey]
            g["item_count"] += 1
            g["total_size"] += int(row.get("file_size") or 0)
            if row["status"] == "needs_confirm":
                g["needs_confirm_count"] += 1
            if row["status"] == "failed":
                g["failed_count"] += 1
            id_src = str(row.get("identify_source") or "rule")
            if id_src == "ai_hit":
                g["ai_hit_count"] += 1
            elif id_src == "ai_miss":
                g["ai_miss_count"] += 1
            if id_src not in g["identify_sources"]:
                g["identify_sources"].append(id_src)
            if row["source_label"] not in g["source_labels"]:
                g["source_labels"].append(row["source_label"])
            g["record_ids"].append(row["record_id"])
            if len(g["sample_items"]) < 8:
                g["sample_items"].append(row)
        work_list = [buckets[k] for k in order]
        total = len(work_list)
        start = (safe_page - 1) * safe_size
        return {
            "group_by": "work",
            "total": total,
            "page": safe_page,
            "page_size": safe_size,
            "counts": counts,
            "accounts": accounts,
            "items": [],
            "works": work_list[start : start + safe_size],
        }

    total = len(filtered)
    start = (safe_page - 1) * safe_size
    return {
        "group_by": "item",
        "total": total,
        "page": safe_page,
        "page_size": safe_size,
        "counts": counts,
        "accounts": accounts,
        "items": filtered[start : start + safe_size],
        "works": [],
    }


def _resolve_records_by_ids(db: Session, record_ids: list[str]) -> list[dict[str, Any]]:
    wanted = {str(x).strip() for x in (record_ids or []) if str(x).strip()}
    if not wanted:
        return []
    all_rows = _collect_unified_records(db, limit_per_table=2500)
    return [r for r in all_rows if r["record_id"] in wanted]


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


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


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
    """按多级相对路径后缀（作品目录/季/文件名）或 .strm 解码目标 URL 精确匹配，严禁仅凭裸 stem 全库删。"""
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


def invalidate_lsdir_cache_for_paths(db: Session, *, account_id: int | None, paths: list[str]) -> int:
    """站内写操作（删/移/改名）后当场定向清理对应目录与文件缓存，杜绝幽灵记录（转义 LIKE 通配符）。"""
    if not account_id or not paths:
        return 0
    deleted_total = 0
    for raw in paths:
        norm = _norm_path(raw)
        if not norm or norm == "/":
            continue
        escaped_prefix = _escape_like(norm.rstrip("/") + "/")
        res = db.execute(
            delete(DriveAccountLsdirCache).where(
                DriveAccountLsdirCache.account_id == int(account_id),
                (DriveAccountLsdirCache.full_path == norm)
                | (DriveAccountLsdirCache.full_path.like(escaped_prefix + "%", escape="\\")),
            )
        )
        deleted_total += int(res.rowcount or 0)
    return deleted_total


def preview_thorough_delete(
    db: Session,
    *,
    record_ids: list[str],
    mode: str = "record_only",
) -> dict[str, Any]:
    """三档删除前的影响范围预览（严守防呆红线）。"""
    rows = _resolve_records_by_ids(db, record_ids)
    if not rows:
        raise not_found("ORGANIZE_RECORD_NOT_FOUND", "未找到选中的整理记录")

    cloud_targets = [
        {"account_name": r["account_name"], "path": r["target_path"] or r["origin_path"], "fid": r["fid"]}
        for r in rows
        if r["storage_kind"] == "cloud" and (r["target_path"] or r["origin_path"])
    ]
    local_targets = [
        r["target_path"] or r["origin_path"]
        for r in rows
        if r["storage_kind"] == "local" and (r["target_path"] or r["origin_path"])
    ]
    strm_hits = _find_matching_strm_files(db, rows) if mode == "thorough" else []
    related_tasks = _find_related_drama_tasks(db, rows) if mode == "thorough" else []

    warnings: list[str] = []
    if mode == "record_and_media":
        warnings.append("将删除网盘/本地对应媒体文件，并立即刷新该目录缓存防止旧路径残留。")
    elif mode == "thorough":
        warnings.append("高危连根清理：将同步删除记录、云盘/本地媒体文件与对应本地 .strm/.nfo；若勾选暂停关联追剧任务，可彻底防止定时任务重新拉回。")

    return {
        "mode": mode,
        "record_count": len(rows),
        "cloud_files": cloud_targets[:50],
        "cloud_file_count": len(cloud_targets),
        "local_files": local_targets[:50],
        "local_file_count": len(local_targets),
        "strm_files": [str(p) for p in strm_hits[:50]],
        "strm_file_count": len(strm_hits),
        "related_tasks": [
            {
                "id": int(t.id),
                "taskname": str(t.taskname),
                "enabled": bool(t.enabled),
                "savepath": str(t.savepath or ""),
            }
            for t in related_tasks
        ],
        "warnings": warnings,
    }


def execute_thorough_delete(
    db: Session,
    *,
    record_ids: list[str],
    mode: str = "record_only",
    pause_related_tasks: bool = True,
    deleted_by: str = "",
    defer_media_sync: bool = False,
) -> dict[str, Any]:
    """执行三档删除（record_only / record_and_media / thorough）。"""
    if mode not in ("record_only", "record_and_media", "thorough"):
        raise bad_request("VALIDATION_ERROR", f"不支持的删除档位：{mode}")

    rows = _resolve_records_by_ids(db, record_ids)
    if not rows:
        raise not_found("ORGANIZE_RECORD_NOT_FOUND", "未找到选中的整理记录")

    deleted_records = 0
    deleted_cloud = 0
    deleted_local = 0
    deleted_strm = 0
    cache_evicted = 0
    paused_tasks: list[str] = []
    errors: list[str] = []

    # 1) 删除云盘 / 本地媒体文件（仅第 2/3 档）
    if mode in ("record_and_media", "thorough"):
        by_account: dict[int, list[dict[str, Any]]] = {}
        for r in rows:
            if r["storage_kind"] == "cloud" and r.get("account_id"):
                by_account.setdefault(int(r["account_id"]), []).append(r)
            elif r["storage_kind"] == "local":
                target_p = r["target_path"] or r["origin_path"]
                if target_p:
                    try:
                        validate_local_organize_path(target_p, field_name="target_path")
                        p_obj = Path(target_p)
                        if p_obj.is_symlink() or p_obj.is_file():
                            p_obj.unlink()
                            deleted_local += 1
                    except Exception as exc:
                        errors.append(f"删除本地文件失败 {target_p}: {exc}")

        for acc_id, acc_rows in by_account.items():
            fids = [str(r["fid"]) for r in acc_rows if r.get("fid")]
            paths = [str(r["target_path"] or r["origin_path"]) for r in acc_rows if (r.get("target_path") or r.get("origin_path"))]
            trashed_now = 0
            try:
                trash_res = drive_trash.trash_drive_files(
                    db,
                    account_id=acc_id,
                    fids=fids or None,
                    paths=paths or None,
                    dry_run=False,
                    confirm=True,
                    permanent=False,
                    deleted_by=deleted_by,
                    reason=f"整理记录删除({mode})",
                )
                trashed_now = int((trash_res or {}).get("trashed_count") or 0)
                deleted_cloud += trashed_now
                if not bool((trash_res or {}).get("ok", True)) or (paths and trashed_now == 0):
                    raw_errs = (trash_res or {}).get("errors") or []
                    err_hint = "; ".join(str(x) for x in raw_errs[:3]) if raw_errs else "云端未命中或移入回收站返回 0"
                    errors.append(f"删除云盘文件未成功(账号#{acc_id}): {err_hint}")
            except Exception as exc:
                errors.append(f"删除云盘文件失败(账号#{acc_id}): {exc}")
            # 仅在确实删成（或明确需要清理）时剔除对应 lsdir_cache，避免删盘失败仍误清正常缓存
            if trashed_now > 0:
                cache_evicted += invalidate_lsdir_cache_for_paths(db, account_id=acc_id, paths=paths)

    # 2) 第 3 档：清理本地 .strm / .nfo / 海报并可选暂停关联追剧任务
    if mode == "thorough":
        strm_hits = _find_matching_strm_files(db, rows)
        for sp in strm_hits:
            try:
                if sp.is_file():
                    sp.unlink()
                    deleted_strm += 1
                for suf in (".nfo", "-thumb.jpg", "-mediainfo.json"):
                    side = sp.with_name(sp.stem + suf)
                    if side.is_file():
                        side.unlink()
            except OSError as exc:
                errors.append(f"清理 STRM 失败 {sp}: {exc}")

        if pause_related_tasks:
            for task in _find_related_drama_tasks(db, rows):
                if task.enabled:
                    task.enabled = False
                    paused_tasks.append(str(task.taskname))

    # 3) 删除数据库记录行（同步按 source_id 隔离清理对应 MonitorFileRecord，避免跨账号同名误清台账）
    plan_ids = [int(r["raw_id"]) for r in rows if r["source_kind"] == "monitor"]
    drama_file_ids = [int(r["raw_id"]) for r in rows if r["source_kind"] == "drama"]
    if plan_ids:
        res1 = db.execute(delete(MonitorOrganizePlanItem).where(MonitorOrganizePlanItem.id.in_(plan_ids)))
        deleted_records += int(res1.rowcount or 0)
        by_src: dict[int | None, tuple[list[str], list[str]]] = {}
        for r in rows:
            if r["source_kind"] != "monitor":
                continue
            sid = int(r["source_id"]) if r.get("source_id") is not None else None
            bucket = by_src.setdefault(sid, ([], []))
            if r.get("fid"):
                bucket[0].append(str(r["fid"]))
            if r.get("target_path"):
                bucket[1].append(str(r["target_path"]))
        for sid, (fids_s, dests_s) in by_src.items():
            if fids_s:
                conds = [MonitorFileRecord.fid.in_(fids_s)]
                if sid is not None:
                    conds.append(MonitorFileRecord.source_id == sid)
                db.execute(delete(MonitorFileRecord).where(*conds))
            if dests_s and sid is not None:
                db.execute(
                    delete(MonitorFileRecord).where(
                        MonitorFileRecord.source_id == sid,
                        MonitorFileRecord.dest_path.in_(dests_s),
                    )
                )
    if drama_file_ids:
        res2 = db.execute(delete(TaskExecutionFile).where(TaskExecutionFile.id.in_(drama_file_ids)))
        deleted_records += int(res2.rowcount or 0)

    operation_logs.write_operation_log(
        db,
        module="organize_records",
        action=f"delete_{mode}",
        status="partial" if errors else "success",
        trigger="manual",
        target_type="organize_records",
        target_id=",".join(record_ids[:5]),
        target_name=f"{len(rows)} 条记录",
        summary=f"三档删除({mode})：清记录 {deleted_records}、云盘 {deleted_cloud}、本地 {deleted_local}、STRM {deleted_strm}、暂停追剧 {len(paused_tasks)}",
        detail={
            "mode": mode,
            "deleted_records": deleted_records,
            "deleted_cloud": deleted_cloud,
            "deleted_local": deleted_local,
            "deleted_strm": deleted_strm,
            "cache_evicted": cache_evicted,
            "paused_tasks": paused_tasks,
            "errors": errors,
        },
    )
    db.flush()

    pending_sync: dict[str, Any] | None = None
    if mode in ("record_and_media", "thorough") and (deleted_cloud > 0 or deleted_local > 0 or deleted_strm > 0):
        touched = [str(r.get("target_path") or r.get("origin_path") or "") for r in rows]
        cloud_acc_ids = {int(r["account_id"]) for r in rows if r.get("storage_kind") == "cloud" and r.get("account_id")}
        pending_sync = {
            "storage_kind": "cloud" if cloud_acc_ids else "local",
            "account_id": next(iter(cloud_acc_ids), None),
            "touched_paths": touched,
            "trigger": f"organize_records.delete_{mode}",
            "rebuild_strm": bool(cloud_acc_ids),
            "refresh_media": True,
        }
        if not defer_media_sync:
            sync_after_storage_mutation(db, **pending_sync)

    out: dict[str, Any] = {
        "ok": len(errors) == 0,
        "mode": mode,
        "deleted_records": deleted_records,
        "deleted_cloud": deleted_cloud,
        "deleted_local": deleted_local,
        "deleted_strm": deleted_strm,
        "cache_evicted": cache_evicted,
        "paused_tasks": paused_tasks,
        "errors": errors,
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
    naming_preset = str(payload.get("naming_preset") or "global").strip().lower()
    custom_tv_template = str(payload.get("custom_tv_template") or "").strip()
    custom_movie_template = str(payload.get("custom_movie_template") or "").strip()
    magic_regex_key = str(payload.get("magic_regex_key") or "").strip()
    variety_mode = str(payload.get("variety_mode") or "global").strip().lower()
    variety_extra_policy = str(payload.get("variety_extra_policy") or "").strip().lower()
    from app.services.monitor_organize import episode_seq as _ep_seq

    exclude_keywords = _ep_seq.normalize_exclude_keywords(payload.get("exclude_keywords"))
    raw_skip_unmatched = payload.get("tmdb_season_skip_unmatched", False)
    if not isinstance(raw_skip_unmatched, bool):
        raise bad_request("VALIDATION_ERROR", "tmdb_season_skip_unmatched 必须为布尔值")
    tmdb_season_skip_unmatched = raw_skip_unmatched
    classify_by_type = bool(payload.get("classify_by_type", False))
    classify_by_category = bool(payload.get("classify_by_category", False))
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
                "orig_episode": orig_ep,
                "episode": eff_ep,
                "category": eff_cat,
                "excluded": row_excluded,
                "excluded_reason": row_excluded_reason,
                "conflict": False,
                "conflict_reason": "",
            }
        )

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
            tmdb_id_override=int(tmdb_id_override) if tmdb_id_override not in (None, "") else None,
            plan_warnings=plan_warnings,
            item_overrides_map=item_overrides_map,
            tmdb_season_skip_unmatched=tmdb_season_skip_unmatched,
        )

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
                dst_exists = os.path.exists(dst_path)
            except Exception as exc:
                logger.debug("preview local path guard skipped exists probe for %s: %s", dst_path, exc)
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
                clean_sidecar_only=(not is_local),
            )
        )
    return cleaned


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

    # 可选同步保存为全局片名纠正规则
    if payload.get("save_as_identify_word") and payload.get("tmdb_id"):
        raw_pat = str(payload.get("identify_word_pattern") or "").strip()
        if not raw_pat and plan_res["items"]:
            op = plan_res["items"][0]["origin_path"].strip("/")
            segs = [s for s in op.split("/") if s]
            raw_pat = segs[-2] if len(segs) >= 2 else os.path.splitext(plan_res["items"][0]["origin_name"])[0]
        if raw_pat:
            escaped = re.escape(raw_pat)
            existing = identify_words.get_global_identify_words(db)
            if not any(r.get("rule_type") == "tmdb_bind" and r.get("pattern") == escaped for r in existing):
                existing.append(
                    {
                        "enabled": True,
                        "rule_type": "tmdb_bind",
                        "pattern": escaped,
                        "replacement": "",
                        "tmdb_id": int(payload["tmdb_id"]),
                        "media_type": str(payload.get("media_type") or "tv"),
                        "season": int(payload["season"]) if payload.get("season") not in (None, "") else None,
                        "episode_offset": 0,
                        "note": f"手动整理沉淀→{payload.get('title') or raw_pat}",
                    }
                )
                identify_words.save_global_identify_words(db, existing)
                # v2.41.3: 沉淀识别词后立即提交释放 SQLite 写锁，避免后续云盘 API 循环期间长期锁库
                db.commit()

    succeeded = 0
    skipped = 0
    failed = 0
    stopped = False
    results: list[dict[str, Any]] = []
    moves_log: list[dict[str, Any]] = []

    adapter = None
    resolved_acc_id: int | None = int(account_id) if account_id else None
    resolved_acc_name: str = account_name
    if storage_kind == "cloud":
        acc = db.get(DriveAccount, resolved_acc_id) if resolved_acc_id else None
        if acc is None and account_name:
            acc = db.execute(select(DriveAccount).where(DriveAccount.name == account_name)).scalars().first()
        if acc is None:
            raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "未找到对应的云盘账号，无法执行云端手动整理")
        resolved_acc_id = int(acc.id)
        resolved_acc_name = str(acc.name or "")
        adapter, _ = resolve_write_adapter(db, resolved_acc_name, prefer_drive_type=str(acc.drive_type or ""))

    touched_cloud_paths: list[str] = []
    touched_local_paths: list[str] = []
    cloud_dir_cache: dict[str, str] = {}
    sidecar_source_entries_cache: dict[str, list[dict[str, Any]]] = {}
    moved_src_dirs: list[str] = []
    sidecars_moved = 0
    total_items = len(plan_res["items"])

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
                validate_local_organize_path(item["origin_path"], field_name="origin_path")
                validate_local_organize_path(item["target_path"], field_name="target_path")
                src_p = Path(item["origin_path"])
                dst_p = Path(item["target_path"])
                if not src_p.exists():
                    raise FileNotFoundError(f"源文件不存在：{src_p}")
                dst_p.parent.mkdir(parents=True, exist_ok=True)
                eff_act = "move" if action in ("auto", "move", "rename") else action
                if eff_act == "hardlink":
                    os.link(src_p, dst_p)
                elif eff_act == "symlink":
                    os.symlink(src_p, dst_p)
                elif eff_act == "copy":
                    shutil.copy2(src_p, dst_p)
                else:
                    shutil.move(str(src_p), str(dst_p))
                # v2.42.0: 联动搬移/复制同目录伴随字幕
                sub_outcomes = applier.move_companion_sidecars_local(
                    source_dir=str(src_p.parent),
                    target_dir=str(dst_p.parent),
                    video_origin_name=item["origin_name"],
                    video_target_name=item["target_name"],
                    eff_action=eff_act,
                )
                sidecars_moved += sum(1 for o in sub_outcomes if o.status == "applied")
                if eff_act == "move" and str(src_p.parent) != str(dst_p.parent):
                    moved_src_dirs.append(str(src_p.parent))
                touched_local_paths.extend([item["origin_path"], item["target_path"]])
                succeeded += 1
                moves_log.append(
                    {
                        "fid": "",
                        "origin_path": item["origin_path"],
                        "origin_name": item["origin_name"],
                        "target_path": item["target_path"],
                        "target_name": item["target_name"],
                        "eff_action": eff_act,
                    }
                )
                results.append({**item, "status": "success", "message": f"本地整理成功（{eff_act}）"})
            except Exception as exc:
                failed += 1
                results.append({**item, "status": "failed", "message": str(exc)})
        else:
            try:
                fid = item["fid"] or applier.resolve_fid_with_fallback(adapter, item["origin_path"])
                if not fid:
                    raise ValueError(f"云盘找不到源文件：{item['origin_path']}")
                origin_dir = item["origin_path"].rsplit("/", 1)[0] or "/"
                need_move = action != "rename" and item["target_dir"] != origin_dir
                if need_move and getattr(adapter, "supports_move", True) is False:
                    raise ValueError("该网盘不支持移动，请改用仅重命名或转存直落")
                if need_move:
                    dst_dir_fid = applier.ensure_dir_path(adapter, item["target_dir"], cloud_dir_cache)
                    if not dst_dir_fid:
                        raise ValueError(f"云盘创建目标目录失败：{item['target_dir']}")
                    mresp = adapter.move_files([fid], dst_dir_fid)
                    if isinstance(mresp, dict) and mresp.get("code") not in (None, 0):
                        raise ValueError(f"云盘移动失败：code={mresp.get('code')} {mresp.get('message') or ''}")
                if item["target_name"] != item["origin_name"]:
                    rresp = adapter.rename(fid, item["target_name"])
                    if isinstance(rresp, dict) and rresp.get("code") not in (None, 0):
                        raise ValueError(f"云盘重命名失败：code={rresp.get('code')} {rresp.get('message') or ''}")
                # v2.42.0: 云盘伴随字幕同步移动/改名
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
                        "fid": str(fid),
                        "origin_path": item["origin_path"],
                        "origin_name": item["origin_name"],
                        "target_path": item["target_path"],
                        "target_name": item["target_name"],
                        "eff_action": "rename" if action == "rename" else "move",
                    }
                )
                results.append({**item, "status": "success", "message": "云端整理完成"})
            except Exception as exc:
                failed += 1
                results.append({**item, "status": "failed", "message": str(exc)})

    cleaned_dirs: list[str] = []
    if moved_src_dirs and bool(payload.get("cleanup_empty_dirs", True)):
        try:
            cleaned_dirs = _cleanup_manual_organize_empty_dirs(
                db,
                adapter=adapter,
                storage_kind=storage_kind,
                account_id=resolved_acc_id,
                account_name=resolved_acc_name,
                explicit_source_root=str(payload.get("source_root") or "").strip(),
                target_root=target_root,
                moved_src_dirs=moved_src_dirs,
            )
        except Exception as clean_exc:
            logger.warning("manual_organize cleanup_empty_dirs warning: %s", clean_exc)

    if callable(progress_cb):
        try:
            progress_cb(succeeded + skipped + failed, total_items, "收尾中…")
        except Exception as cb_exc:
            logger.debug("manual_organize final progress_cb warning: %s", cb_exc)

    if storage_kind == "cloud" and resolved_acc_id and touched_cloud_paths:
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
                    paths=new_paths,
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
        pending_sync = {
            "storage_kind": storage_kind,
            "account_id": resolved_acc_id,
            "touched_paths": all_touched,
            "trigger": "organize_records.manual_organize",
            "rebuild_strm": (storage_kind == "cloud") and bool(payload.get("sync_strm", True)),
            "refresh_media": True,
        }
        if not defer_media_sync:
            sync_after_storage_mutation(db, **pending_sync)

    batch_id = operation_logs.write_operation_log(
        db,
        module="organize_records",
        action="manual_organize",
        status="stopped" if stopped else ("success" if failed == 0 else ("partial" if succeeded > 0 else "failed")),
        trigger="manual",
        target_type="manual_organize",
        target_id=str(resolved_acc_id or "local"),
        target_name=resolved_acc_name or f"{len(plan_res['items'])} 个文件",
        summary=f"手动整理（{storage_kind}/{action}）：成功 {succeeded} / 跳过 {skipped} / 失败 {failed}" + ("（已安全停止）" if stopped else ""),
        detail={
            "actor": actor,
            "storage_kind": storage_kind,
            "account_id": resolved_acc_id,
            "account_name": resolved_acc_name,
            "action": action,
            "target_root": target_root,
            "succeeded": succeeded,
            "skipped": skipped,
            "failed": failed,
            "stopped": stopped,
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
                    "source_path": str(r.get("source_path") or ""),
                    "dest_path": str(r.get("dest_path") or ""),
                    "size": int(r.get("size") or 0),
                }
                for r in results
                if isinstance(r, dict) and r.get("ok") and not r.get("skipped")
            ]
            plug_res = dispatch_organize_plugins(
                {
                    "event": "manual_organize_done",
                    "batch_id": batch_id,
                    "storage_kind": storage_kind,
                    "account_name": resolved_acc_name or "",
                    "target_root": target_root,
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
    """v2.39.13 / v2.39.14: 供「影视发现」页交叉核对已入库（绿色对勾）与追更中（蓝色徽标），
    同步核验云盘 lsdir_cache / 本地文件是否存在，避免已删作品残留虚假「✓ 已入库」徽标（零 DB 迁移）。"""
    records = _collect_unified_records(db, limit_per_table=1500)

    # 预加载具备 lsdir_cache 的云盘账号与实时文件路径集合，用于剔除已删除作品的历史记录
    accounts_with_cache: set[int] = set()
    cached_paths_by_acc: dict[int, set[str]] = {}
    try:
        cache_aids = db.execute(select(DriveAccountLsdirCache.account_id).distinct()).scalars().all()
        for aid_val in cache_aids:
            accounts_with_cache.add(int(aid_val))
            cached_paths_by_acc.setdefault(int(aid_val), set())
        if accounts_with_cache:
            crows = db.execute(
                select(DriveAccountLsdirCache.account_id, DriveAccountLsdirCache.full_path).where(
                    DriveAccountLsdirCache.is_dir.is_(False),
                )
            ).all()
            for r_aid, r_fp in crows:
                norm_p = _norm_path(r_fp).lower()
                if norm_p:
                    cached_paths_by_acc.setdefault(int(r_aid), set()).add(norm_p)
    except Exception as exc:
        logger.debug("build_library_status_index 加载 lsdir_cache 失败: %s", exc)

    in_library: dict[str, dict[str, Any]] = {}
    for rec in records:
        if rec.get("status") != "success":
            continue
        tid = rec.get("tmdb_id")
        if not tid:
            continue
        tp = str(rec.get("target_path") or "").strip()
        if rec.get("storage_kind") == "local":
            if tp and not Path(tp).is_file():
                continue
        else:
            rec_aid = rec.get("account_id")
            if rec_aid is not None and int(rec_aid) in accounts_with_cache:
                norm_tp = _norm_path(tp).lower()
                if not norm_tp or norm_tp not in cached_paths_by_acc.get(int(rec_aid), set()):
                    continue

        mt = "movie" if str(rec.get("media_type") or "").lower() == "movie" else "tv"
        key = f"{mt}:{int(tid)}"
        if key not in in_library:
            in_library[key] = {
                "tmdb_id": int(tid),
                "media_type": mt,
                "title": rec.get("title") or "",
                "storage_label": rec.get("storage_label") or "云盘",
                "target_dir": rec.get("target_dir") or "",
                "category": rec.get("category") or "",
                "item_count": 1,
            }
        else:
            in_library[key]["item_count"] = int(in_library[key].get("item_count") or 0) + 1

    tracking: dict[str, dict[str, Any]] = {}
    tasks = db.execute(select(Task)).scalars().all()
    for t in tasks:
        tid = getattr(t, "tmdb_id", None)
        if not tid:
            continue
        mt = "movie" if str(getattr(t, "tmdb_media_type", "") or "").lower() == "movie" else "tv"
        key = f"{mt}:{int(tid)}"
        tracking[key] = {
            "task_id": int(t.id),
            "taskname": str(getattr(t, "taskname", "") or ""),
            "enabled": bool(getattr(t, "enabled", True)),
            "savepath": str(getattr(t, "savepath", "") or ""),
            "account_name": str(getattr(t, "account_name", "") or ""),
        }
    return {
        "in_library": in_library,
        "tracking": tracking,
        "in_library_count": len(in_library),
        "tracking_count": len(tracking),
    }
