"""v3.2.0: 影视发现「已入库 / 追更中」统一状态索引（拆薄自 organize_records.py 守住结构棘轮）。

聚合三类权威来源（零 DB 迁移）：
1. 本系统监控整理明细（`monitor_organize_plan_items`）+ 追剧转存明细（`task_execution_files`），并按本地文件 / 云盘 `lsdir_cache` 剔除已删残留；
2. 本地 STRM 刮削台账（`strm_scrape_items`，`status='scraped'` 且带 `tmdb_id`），并与 `strm_manifest_entries` 交叉核验防幽灵；
3. 云盘 `drive_account_lsdir_cache` 存量片库视频路径中自带 `[tmdb=xxx]` / `{tmdb-xxx}` / `(tmdbid=xxx)` 标签的作品。
"""

from __future__ import annotations

import logging
from pathlib import Path
import re
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services.dl302_strm_parts.manifest_paths import effective_manifest_rel_path
from app.models.strm_manifest_entry import StrmManifestEntry
from app.models.strm_scrape import StrmScrapeItem
from app.models.task import Task

logger = logging.getLogger(__name__)

_VIDEO_EXTS = frozenset(
    {
        ".mp4", ".mkv", ".ts", ".m2ts", ".mov", ".avi",
        ".rmvb", ".flv", ".wmv", ".iso", ".webm", ".mpg", ".mpeg", ".vob", ".strm",
    }
)
_PATH_TMDB_TAG_RE = re.compile(
    r"[\[\{\(]\s*tmdb(?:id)?\s*[=:\-]\s*(\d{1,10})\s*[\]\}\)]",
    re.IGNORECASE,
)
_TV_PATH_HINT_RE = re.compile(
    r"(?:^|/)(?:电视剧|剧集|连续剧|综艺|动漫|动画|番剧|国漫|日漫|美剧|日剧|韩剧|日韩剧|欧美剧|国产剧|港台剧|纪录片|tv|tv\s*shows?|series|anime|season\s*\d+)(?:/|$)|(?:\bS\d{1,2}E\d{1,3}\b)",
    re.IGNORECASE,
)
_MOVIE_PATH_HINT_RE = re.compile(
    r"(?:^|/)(?:电影|外语电影|华语电影|动画电影|movies?|films?)(?:/|$)",
    re.IGNORECASE,
)


def _norm_path(raw: str | None) -> str:
    s = str(raw or "").strip().replace("\\", "/")
    if not s:
        return ""
    s = re.sub(r"/{2,}", "/", s)
    if len(s) > 1 and s.endswith("/"):
        s = s[:-1]
    return s


def _infer_media_type_from_path(full_path: str) -> str:
    if _TV_PATH_HINT_RE.search(full_path):
        return "tv"
    if _MOVIE_PATH_HINT_RE.search(full_path):
        return "movie"
    return "movie"


def _extract_title_from_tmdb_path(full_path: str) -> str:
    parts = [p for p in full_path.split("/") if p]
    for seg in reversed(parts[:-1] or parts):
        if _PATH_TMDB_TAG_RE.search(seg):
            cleaned = _PATH_TMDB_TAG_RE.sub("", seg).strip(" -_.")
            # 去掉类似 "A-奥德赛-2026" 的字母索引前缀与尾年份
            cleaned = re.sub(r"^[A-Z0-9]-", "", cleaned)
            cleaned = re.sub(r"[-.\s(（]*(?:19|20)\d{2}[)）\s]*$", "", cleaned).strip(" -_.")
            if cleaned:
                return cleaned
    return Path(full_path).stem


def _merge_strm_scrape_entries(
    db: Session,
    *,
    in_library: dict[str, dict[str, Any]],
    accounts_by_name: dict[str, DriveAccount],
) -> None:
    try:
        manifest_rows = db.execute(select(effective_manifest_rel_path(StrmManifestEntry))).scalars().all()
        manifest_paths: set[str] = {str(p).replace("\\", "/").lstrip("/") for p in manifest_rows if p}
        manifest_prefixes: set[str] = {p.split("/", 1)[0] for p in manifest_paths if "/" in p}

        scrape_rows = db.execute(
            select(
                StrmScrapeItem.media_type,
                StrmScrapeItem.tmdb_id,
                StrmScrapeItem.title,
                StrmScrapeItem.dir_rel,
                StrmScrapeItem.rel_path,
            ).where(
                StrmScrapeItem.status == "scraped",
                StrmScrapeItem.tmdb_id.is_not(None),
                StrmScrapeItem.tmdb_id > 0,
            )
        ).all()
    except Exception as exc:
        logger.debug("build_library_status_index 加载 strm_scrape_items 失败: %s", exc)
        return

    strm_counts: dict[str, int] = {}
    for raw_mt, raw_tid, raw_title, raw_dir, raw_rel in scrape_rows:
        tid_s = str(raw_tid or "").strip()
        if not tid_s.isdigit():
            continue
        tid = int(tid_s)
        if tid <= 0:
            continue
        rel_norm = str(raw_rel or "").replace("\\", "/").lstrip("/")
        if manifest_paths and rel_norm:
            top_prefix = rel_norm.split("/", 1)[0] if "/" in rel_norm else ""
            if top_prefix in manifest_prefixes and rel_norm not in manifest_paths:
                continue

        mt = "movie" if str(raw_mt or "").strip().lower() == "movie" else "tv"
        key = f"{mt}:{tid}"
        strm_counts[key] = strm_counts.get(key, 0) + 1
        if key in in_library:
            continue
        top_seg = rel_norm.split("/", 1)[0] if "/" in rel_norm else ""
        if top_seg and top_seg in accounts_by_name:
            storage_label = f"{top_seg} · STRM 媒体库"
        elif top_seg:
            storage_label = f"{top_seg} · STRM"
        else:
            storage_label = "STRM 媒体库"
        in_library[key] = {
            "tmdb_id": tid,
            "media_type": mt,
            "title": str(raw_title or "").strip(),
            "storage_label": storage_label,
            "target_dir": str(raw_dir or "").strip(),
            "category": "",
            "item_count": 0,
            "source": "strm_scrape",
        }
    for key, cnt in strm_counts.items():
        entry = in_library.get(key)
        if entry is not None and entry.get("source") == "strm_scrape":
            entry["item_count"] = cnt


def _merge_lsdir_tmdb_entries(
    *,
    lsdir_tmdb_hits: list[tuple[int, str, int]],
    in_library: dict[str, dict[str, Any]],
    accounts_by_id: dict[int, DriveAccount],
) -> None:
    if not lsdir_tmdb_hits:
        return
    # 记录已被权威来源（整理台账 / STRM 刮削）确认过的 tmdb_id，避免路径推断出反向 media_type 重复占位
    authoritative_tids: set[int] = {int(v["tmdb_id"]) for v in in_library.values() if v.get("tmdb_id")}
    lsdir_counts: dict[str, int] = {}
    for aid, full_path, tid in lsdir_tmdb_hits:
        if tid in authoritative_tids:
            continue
        mt = _infer_media_type_from_path(full_path)
        key = f"{mt}:{tid}"
        lsdir_counts[key] = lsdir_counts.get(key, 0) + 1
        if key in in_library:
            continue
        acc = accounts_by_id.get(aid)
        acc_label = str(getattr(acc, "name", "") or "").strip() or "云盘"
        parent_dir = _norm_path(str(Path(full_path).parent))
        in_library[key] = {
            "tmdb_id": tid,
            "media_type": mt,
            "title": _extract_title_from_tmdb_path(full_path),
            "storage_label": f"{acc_label} · 媒体库",
            "target_dir": parent_dir,
            "category": "",
            "item_count": 0,
            "source": "lsdir_tmdb",
        }
    for key, cnt in lsdir_counts.items():
        entry = in_library.get(key)
        if entry is not None and entry.get("source") == "lsdir_tmdb":
            entry["item_count"] = cnt


def build_library_status_index_impl(
    db: Session,
    *,
    collect_unified_records: Callable[..., list[dict[str, Any]]],
) -> dict[str, Any]:
    """构建「影视发现」页已入库 + 追更中统一索引。"""
    records = collect_unified_records(db, limit_per_table=1500)

    accounts = db.execute(select(DriveAccount)).scalars().all()
    accounts_by_id: dict[int, DriveAccount] = {int(a.id): a for a in accounts}
    accounts_by_name: dict[str, DriveAccount] = {
        str(a.name).strip(): a for a in accounts if str(getattr(a, "name", "") or "").strip()
    }

    # 一次读取 lsdir_cache 文件路径：同时服务于「已删残留剔除」与「[tmdb=xxx] 存量片库识别」
    accounts_with_cache: set[int] = set()
    cached_paths_by_acc: dict[int, set[str]] = {}
    lsdir_tmdb_hits: list[tuple[int, str, int]] = []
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
                aid_int = int(r_aid)
                fp_str = str(r_fp or "")
                norm_p = _norm_path(fp_str).lower()
                if norm_p:
                    cached_paths_by_acc.setdefault(aid_int, set()).add(norm_p)
                if "tmdb" in norm_p:
                    ext = Path(fp_str).suffix.lower()
                    if ext in _VIDEO_EXTS:
                        m_tid = _PATH_TMDB_TAG_RE.search(fp_str)
                        if m_tid:
                            tid_val = int(m_tid.group(1))
                            if tid_val > 0:
                                lsdir_tmdb_hits.append((aid_int, _norm_path(fp_str), tid_val))
    except Exception as exc:
        logger.debug("build_library_status_index 加载 lsdir_cache 失败: %s", exc)

    # 1) 本系统监控整理 & 追剧转存成功记录（带存活性核验）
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

    # 2) STRM 刮削台账（覆盖存量已入库片库，带 manifest 防幽灵核验）
    _merge_strm_scrape_entries(db, in_library=in_library, accounts_by_name=accounts_by_name)

    # 3) 云盘 lsdir_cache 带 [tmdb=xxx] 标签的存量视频兜底
    _merge_lsdir_tmdb_entries(
        lsdir_tmdb_hits=lsdir_tmdb_hits,
        in_library=in_library,
        accounts_by_id=accounts_by_id,
    )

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
