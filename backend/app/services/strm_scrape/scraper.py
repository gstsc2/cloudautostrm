"""独立 STRM 库 NFO 刮削器：扫盘建索引、批量/单条刮削（含演员/海报/背景图/分集图）、手动重匹配锁定、孤立元数据清理。"""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait as futures_wait
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from typing import Any, Sequence

from sqlalchemy import case, false as sa_false, func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.path_utils import escape_like as _escape_like
from app.models.strm_scrape import StrmScrapeItem
from app.services.dl302_strm import truncate_component_utf8
from app.services.media_post import nfo as nfo_service
from app.services.media_post.strm import DEFAULT_STRM_ROOT_DIR, load_strm_config_snapshot
from app.services.monitor_organize import identify, episode_groups
from app.services.strm_scrape.interactive import scrape_detached
from app.services.tmdb_cache import classify_tmdb_detail_result, get_tmdb_detail_cached

logger = logging.getLogger(__name__)

# 运行态进度与协同停止信号
_STATE_LOCK = threading.Lock()
_STOP_EVENT = threading.Event()
_PROGRESS: dict[str, Any] = {
    "running": False,
    "paused": False,
    "pause_requested": False,
    "stopped": False,
    "stage": "idle",
    "total": 0,
    "processed": 0,
    "scraped": 0,
    "skipped": 0,
    "failed": 0,
    "works_total": 0,
    "works_done": 0,
    "percent": 0,
    "rate_per_sec": 0.0,
    "eta_seconds": None,
    "elapsed_sec": 0.0,
    "tmdb_cache_hits": 0,
    "tmdb_api_calls": 0,
    "rate_limited_events": 0,
    "workers": 1,
    "tmdb_qps": 5.0,
    "current": "",
    "started_at": None,
    "finished_at": None,
    "message": "",
    "_started_mono": 0.0,
    "_finished_mono": 0.0,
}

_ORPHAN_META_NAMES = {"movie.nfo", "tvshow.nfo", "poster.jpg", "fanart.jpg"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso_z() -> str:
    return _now().isoformat().replace("+00:00", "Z")


def resolve_strm_root(db: Session, strm_root: str | None = None) -> Path:
    if strm_root and str(strm_root).strip():
        return Path(str(strm_root).strip())
    try:
        cfg = load_strm_config_snapshot(db)
        text = str(cfg.get("strm_root_dir") or DEFAULT_STRM_ROOT_DIR).strip() or DEFAULT_STRM_ROOT_DIR
        return Path(text)
    except Exception:
        return Path(DEFAULT_STRM_ROOT_DIR)


def get_progress() -> dict[str, Any]:
    with _STATE_LOCK:
        out = {k: v for k, v in _PROGRESS.items() if not k.startswith("_")}
        started_mono = float(_PROGRESS.get("_started_mono") or 0.0)
        finished_mono = float(_PROGRESS.get("_finished_mono") or 0.0)
        if started_mono > 0:
            end_mono = finished_mono if (finished_mono > 0 and not _PROGRESS.get("running")) else time.monotonic()
            out["elapsed_sec"] = round(max(0.0, end_mono - started_mono), 1)
        else:
            out["elapsed_sec"] = 0.0
        return out


def request_stop() -> bool:
    with _STATE_LOCK:
        if not _PROGRESS["running"]:
            return False
        _STOP_EVENT.set()
        _PROGRESS["pause_requested"] = True
        _PROGRESS["message"] = "正在安全暂停（当前作品写完即停，已完成进度完整保留，下次可直接续刮）..."
        return True


def begin_backfill_progress() -> bool:
    """为组合式索引+补全流程预占运行态，确保索引阶段前端也能实时看到进度并支持暂停。"""
    now_iso = _now_iso_z()
    now_mono = time.monotonic()
    with _STATE_LOCK:
        if _PROGRESS["running"]:
            return False
        _STOP_EVENT.clear()
        _PROGRESS.update(
            {
                "running": True,
                "paused": False,
                "pause_requested": False,
                "stopped": False,
                "stage": "indexing",
                "total": 0,
                "processed": 0,
                "scraped": 0,
                "skipped": 0,
                "failed": 0,
                "works_total": 0,
                "works_done": 0,
                "percent": 1,
                "rate_per_sec": 0.0,
                "eta_seconds": None,
                "elapsed_sec": 0.0,
                "tmdb_cache_hits": 0,
                "tmdb_api_calls": 0,
                "rate_limited_events": 0,
                "current": "",
                "started_at": now_iso,
                "finished_at": None,
                "message": "正在扫描本地 .strm 文件建立索引...",
                "_started_mono": now_mono,
                "_finished_mono": 0.0,
            }
        )
        return True


def finish_backfill_paused(message: str = "已安全暂停（索引阶段已停止，下次可继续）") -> None:
    with _STATE_LOCK:
        _PROGRESS["running"] = False
        _PROGRESS["paused"] = True
        _PROGRESS["pause_requested"] = False
        _PROGRESS["stopped"] = True
        _PROGRESS["stage"] = "paused"
        _PROGRESS["current"] = ""
        _PROGRESS["finished_at"] = _now_iso_z()
        _PROGRESS["_finished_mono"] = time.monotonic()
        _PROGRESS["message"] = message


def abort_backfill_progress(message: str = "") -> None:
    with _STATE_LOCK:
        if _PROGRESS["running"]:
            _PROGRESS["running"] = False
            _PROGRESS["pause_requested"] = False
            _PROGRESS["stage"] = "done" if message else "idle"
            _PROGRESS["current"] = ""
            _PROGRESS["finished_at"] = _now_iso_z()
            _PROGRESS["_finished_mono"] = time.monotonic()
            if message:
                _PROGRESS["message"] = message


def _is_flat_multi_movie_dir(parent_dir: Path) -> bool:
    """P1-R11 (M-24): 快速检测磁盘目录内是否存在 >=2 个 .strm 文件（扁平多电影目录），遇到第 2 个立即短路。"""
    try:
        strm_cnt = 0
        with os.scandir(parent_dir) as it:
            for ent in it:
                if ent.name.lower().endswith(".strm"):
                    strm_cnt += 1
                    if strm_cnt >= 2:
                        return True
    except OSError as exc:
        logger.debug("scraper scandir flat check skipped dir=%s err=%s", parent_dir, exc)
        return False
    return False


def _check_nfo_and_poster(root: Path, rel_path: str, media_type: str | None) -> tuple[bool, bool]:
    full = root / rel_path
    stem = full.stem
    parent = full.parent
    ep_nfo_name = truncate_component_utf8(f"{stem}.nfo")
    stem_poster_name = truncate_component_utf8(f"{stem}-poster.jpg")
    shared_poster = (
        (parent / stem_poster_name).exists()
        or (parent / "poster.jpg").exists()
        or (parent.parent / "poster.jpg").exists()
    )
    if media_type == "movie":
        if _is_flat_multi_movie_dir(parent):
            has_nfo = (parent / ep_nfo_name).exists()
            has_poster = (parent / stem_poster_name).exists()
        else:
            has_nfo = (parent / "movie.nfo").exists() or (parent / ep_nfo_name).exists()
            has_poster = shared_poster
    elif media_type == "tv":
        has_nfo = (parent / ep_nfo_name).exists()
        has_poster = shared_poster
    else:
        if _is_flat_multi_movie_dir(parent):
            has_nfo = (parent / ep_nfo_name).exists() or (parent / "tvshow.nfo").exists()
            has_poster = (parent / stem_poster_name).exists()
        else:
            has_nfo = (
                (parent / ep_nfo_name).exists()
                or (parent / "movie.nfo").exists()
                or (parent / "tvshow.nfo").exists()
            )
            has_poster = shared_poster
    return has_nfo, has_poster


def _load_lsdir_fid_index(db: Session) -> tuple[dict[str, str], dict[str, str]]:
    """从 drive_account_lsdir_cache 构建 (规范化路径 -> fid, 去扩展名路径 -> fid) 索引。"""
    from app.services._parts_b7_fix3.budgets import MAX_ROWS
    from app.models.drive_account import DriveAccount
    from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache

    by_full: dict[str, str] = {}
    by_stem: dict[str, str] = {}
    try:
        acc_names = {
            int(aid): str(aname or "").strip()
            for aid, aname in db.execute(select(DriveAccount.id, DriveAccount.name))
        }
        rows = db.execute(
            select(
                DriveAccountLsdirCache.account_id,
                DriveAccountLsdirCache.full_path,
                DriveAccountLsdirCache.fid,
            ).where(DriveAccountLsdirCache.is_dir.is_(False)).limit(MAX_ROWS + 1).execution_options(yield_per=512)
        )
        for count, (aid, full_path, fid) in enumerate(rows, 1):
            if count > MAX_ROWS:
                raise OverflowError("候选缓存超过全库索引预算")
            fid_str = str(fid or "").strip()[:128]
            fp = str(full_path or "").strip().replace("\\", "/").lstrip("/")
            if not fid_str or not fp:
                continue
            by_full.setdefault(fp, fid_str)
            stem_fp = os.path.splitext(fp)[0]
            if stem_fp:
                by_stem.setdefault(stem_fp, fid_str)
            aname = acc_names.get(int(aid or 0), "")
            if aname:
                acc_fp = f"{aname}/{fp}"
                by_full.setdefault(acc_fp, fid_str)
                if stem_fp:
                    by_stem.setdefault(f"{aname}/{stem_fp}", fid_str)
    except OverflowError:
        raise
    except Exception as exc:
        logger.warning("无法加载来源索引，已停止刮削: %s", exc)
        raise
    return by_full, by_stem


def _resolve_strm_source_fid(
    strm_path: Path,
    rel: str,
    by_full: dict[str, str],
    by_stem: dict[str, str],
) -> str | None:
    """尝试从 .strm 内容 URL 或 lsdir 缓存解析对应云盘文件的稳定 fid。"""
    from urllib.parse import parse_qs, unquote, urlparse

    with strm_path.open("r", encoding="utf-8", errors="ignore") as source:
        url_text = source.readline(65536).strip()

    if url_text:
        try:
            parsed = urlparse(url_text)
            qs = parse_qs(parsed.query)
            for key in ("fid", "file_id", "fs_id"):
                vals = qs.get(key)
                if vals and str(vals[0] or "").strip():
                    return str(vals[0]).strip()[:128]
            url_path = unquote(parsed.path or "").replace("\\", "/").lstrip("/")
            # 去掉 /dl2/<drive>/ 或 /d/ 等路由前缀再匹配
            parts = [p for p in url_path.split("/") if p]
            candidates = [url_path]
            if len(parts) >= 3 and parts[0] in ("dl2", "dl302", "d"):
                candidates.append("/".join(parts[2:]))
            if len(parts) >= 4 and parts[0] in ("dl2", "dl302"):
                candidates.append("/".join(parts[3:]))
            for cand in candidates:
                if cand in by_full:
                    return by_full[cand]
                cand_stem = os.path.splitext(cand)[0]
                if cand_stem in by_stem:
                    return by_stem[cand_stem]
        except Exception as exc:
            logger.debug("parse strm url for fid skipped path=%s: %s", strm_path, exc)

    rel_stem = os.path.splitext(str(rel or "").replace("\\", "/").lstrip("/"))[0]
    if rel_stem and rel_stem in by_stem:
        return by_stem[rel_stem]
    return None


def _is_excluded_rel_segment(seg: str) -> bool:
    """M-24: 统一排除系统/备份目录段（点目录、.trash、_artifacts-backup*），避免索引与孤儿清理误伤备份。"""
    s = str(seg or "").strip()
    if not s:
        return False
    return s.startswith(".") or s == ".trash" or s.startswith("_artifacts-backup")


def _is_excluded_rel_path(rel_path: str) -> bool:
    clean = str(rel_path or "").strip().replace("\\", "/").strip("/")
    if not clean:
        return False
    return any(_is_excluded_rel_segment(seg) for seg in clean.split("/") if seg)


def refresh_index(
    db: Session,
    *,
    strm_root: str | None = None,
    report_progress: bool = False,
) -> dict[str, Any]:
    """按当前 STRM 重新解析 FID，仅同一账号的同一副本可保留锁定和刮削身份。"""
    from app.services._parts_b7_fix3 import budgets, scrape
    from sqlalchemy.orm import load_only

    root = resolve_strm_root(db, strm_root)
    if not root.is_dir():
        return scrape.stopped(root, "mount_error", f"STRM 目录不可用：{root}")
    reason = budgets.library_guard(db, StrmScrapeItem.id)
    if reason:
        return scrape.stopped(root, "memory_guard", reason + "，已跳过全库刮削索引")

    if report_progress:
        with _STATE_LOCK:
            _PROGRESS["stage"] = "indexing"
            _PROGRESS["message"] = "正在扫描本地 .strm 文件建立索引..."

    model = StrmScrapeItem
    query = select(model).options(load_only(
        model.rel_path, model.source_fid, model.media_type, model.has_nfo, model.has_poster, model.status, model.locked
    )).limit(budgets.MAX_ROWS + 1).execution_options(yield_per=512)
    existing_map = {row.rel_path: row for row in db.scalars(query)}
    try:
        if len(existing_map) > budgets.MAX_ROWS:
            raise OverflowError("刮削索引超过全库预算")
        # Keep the output-cliff baseline, but never short-circuit discovery with a cached FID.
        result = scrape.discover(root, dict.fromkeys(existing_map), _load_lsdir_fid_index(db), report_progress)
    except OverflowError as exc:
        return scrape.stopped(root, "memory_guard", str(exc))
    if isinstance(result, dict):
        return result
    discovered, found_paths = result

    # v2.42.1 (Minor-3): 按 (账号前缀, source_fid) 隔离待迁移旧行，避免多账号同 fid 跨账号误迁移
    known_account_names: set[str] = set()
    try:
        from app.models.drive_account import DriveAccount

        known_account_names = {
            str(n or "").strip()
            for n in db.execute(select(DriveAccount.name)).scalars().all()
            if str(n or "").strip()
        }
    except Exception as exc:
        logger.debug("refresh_index load account names skipped: %s", exc)

    def _fid_scope_key(rel_p: str, fid_val: str) -> tuple[str, str]:
        first_seg = str(rel_p or "").strip().replace("\\", "/").lstrip("/").split("/", 1)[0]
        acc_prefix = first_seg if first_seg in known_account_names else ""
        return (acc_prefix, str(fid_val))

    # 找出即将被删掉但带有 source_fid 的旧行，供改名/移动原地迁移保留锁定状态
    missing_by_fid: dict[tuple[str, str], StrmScrapeItem] = {}
    for old_rel, old_row in existing_map.items():
        if old_rel not in found_paths and getattr(old_row, "source_fid", None):
            missing_by_fid.setdefault(_fid_scope_key(old_rel, str(old_row.source_fid)), old_row)

    added = 0
    updated = 0
    migrated_old_rels: set[str] = set()

    for rel, name, dir_rel, src_fid in discovered:
        row = existing_map.get(rel)
        scope_key = _fid_scope_key(rel, src_fid) if src_fid else None
        if row is None and scope_key is not None and scope_key in missing_by_fid:
            # 命中同账号同 fid 改名/移动：原地迁移 rel_path，保留 locked / tmdb_id 等手工元数据
            migrated = missing_by_fid.pop(scope_key)
            migrated_old_rels.add(migrated.rel_path)
            migrated.rel_path = rel
            migrated.file_name = name
            migrated.dir_rel = dir_rel
            migrated.source_fid = src_fid
            has_nfo, has_poster = _check_nfo_and_poster(root, rel, migrated.media_type)
            migrated.has_nfo = has_nfo
            migrated.has_poster = has_poster
            if not migrated.locked and not has_nfo and migrated.status == "scraped":
                migrated.status = "pending"
            updated += 1
            continue

        if row is None:
            parsed = identify.parse_media_name(name, parent_dir=dir_rel)
            work_title = identify.work_title_from_parent(dir_rel)
            title = (parsed.title or work_title or Path(name).stem).strip()
            mtype = identify.media_type_from_path(str(root), dir_rel) or parsed.media_type
            has_nfo, has_poster = _check_nfo_and_poster(root, rel, mtype)
            row = StrmScrapeItem(
                rel_path=rel,
                source_fid=src_fid,
                file_name=name,
                dir_rel=dir_rel,
                media_type=mtype,
                title=title[:500],
                year=parsed.year,
                season=parsed.season,
                episode=parsed.episode,
                status="scraped" if has_nfo else "pending",
                locked=False,
                has_nfo=has_nfo,
                has_poster=has_poster,
            )
            db.add(row)
            added += 1
        else:
            has_nfo, has_poster = _check_nfo_and_poster(root, rel, row.media_type)
            changed = (row.has_nfo, row.has_poster) != (has_nfo, has_poster)
            row.has_nfo, row.has_poster = has_nfo, has_poster
            if row.source_fid != src_fid:
                parsed = identify.parse_media_name(name, parent_dir=dir_rel)
                row.source_fid, row.locked, row.status = src_fid, False, "doubt"
                row.tmdb_id = row.metadata_json = row.poster_path = row.scraped_at = None
                row.media_type = identify.media_type_from_path(str(root), dir_rel) or parsed.media_type
                row.title, row.year = (identify.work_title_from_parent(dir_rel) or parsed.title or name)[:500], parsed.year
                row.season, row.episode = parsed.season, parsed.episode
                row.error = "来源文件已变更，请重新刮削确认"
                changed = True
            elif not row.locked and row.status in {"pending", "scraped"}:
                status = "scraped" if has_nfo else "pending"
                changed |= status != row.status
                row.status = status
            if changed:
                updated += 1

    removed = 0
    for rel, row in existing_map.items():
        if not row.locked and rel not in found_paths and rel not in migrated_old_rels:
            db.delete(row)
            removed += 1

    db.flush()
    return {
        "ok": True,
        "root": str(root),
        "total": len(found_paths),
        "added": added,
        "updated": updated,
        "removed": removed,
        "message": f"索引刷新完成：共 {len(found_paths)} 条（新增 {added} / 更新 {updated} / 移除 {removed}）",
    }


def list_items(
    db: Session,
    *,
    status: str | None = None,
    media_type: str | None = None,
    dir_prefix: str | None = None,
    q: str | None = None,
    only_missing_nfo: bool = False,
    locked: bool | None = None,
    identify_source: str | None = None,
    page: int = 1,
    page_size: int = 50,
) -> dict[str, Any]:
    from app.services.strm_scrape.ai_assist import apply_identify_source_filter

    stmt = select(StrmScrapeItem).where(
        ~StrmScrapeItem.dir_rel.like(".%", escape="\\"),
        ~StrmScrapeItem.dir_rel.like("\\_artifacts-backup%", escape="\\"),
        ~StrmScrapeItem.dir_rel.like("%/.%", escape="\\"),
        ~StrmScrapeItem.dir_rel.like("%/\\_artifacts-backup%", escape="\\"),
    )
    if status is not None and str(status).strip():
        valid_statuses = [
            s.strip().lower()
            for s in str(status).split(",")
            if s.strip().lower() in ("pending", "scraped", "failed", "doubt")
        ]
        if not valid_statuses:
            stmt = stmt.where(sa_false())
        elif len(valid_statuses) == 1:
            stmt = stmt.where(StrmScrapeItem.status == valid_statuses[0])
        else:
            stmt = stmt.where(StrmScrapeItem.status.in_(valid_statuses))
    if locked is not None:
        stmt = stmt.where(StrmScrapeItem.locked.is_(bool(locked)))
    if media_type and media_type in ("movie", "tv"):
        stmt = stmt.where(StrmScrapeItem.media_type == media_type)
    if dir_prefix and dir_prefix.strip():
        pref = dir_prefix.strip().strip("/")
        esc_pref = _escape_like(pref)
        stmt = stmt.where(or_(StrmScrapeItem.dir_rel == pref, StrmScrapeItem.dir_rel.like(f"{esc_pref}/%", escape="\\")))
    if q and q.strip():
        like = f"%{_escape_like(q.strip())}%"
        stmt = stmt.where(
            or_(
                StrmScrapeItem.title.ilike(like, escape="\\"),
                StrmScrapeItem.file_name.ilike(like, escape="\\"),
                StrmScrapeItem.rel_path.ilike(like, escape="\\"),
            )
        )
    if only_missing_nfo:
        stmt = stmt.where(StrmScrapeItem.has_nfo.is_(False))
    if identify_source and str(identify_source).strip():
        stmt = apply_identify_source_filter(stmt, identify_source)

    total = int(db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0)
    p = max(1, int(page))
    ps = max(1, min(200, int(page_size)))
    rows = list(
        db.scalars(
            stmt.order_by(StrmScrapeItem.dir_rel.asc(), StrmScrapeItem.file_name.asc())
            .offset((p - 1) * ps)
            .limit(ps)
        ).all()
    )

    # v2.55.0: SQL 侧单次聚合统计，彻底消除大库拉全表行进 Python 导致 MySQL 超时断连 (2013)
    ai_meta_cond = or_(
        StrmScrapeItem.metadata_json.like('%"identify\\_source": "ai\\_%"', escape="\\"),
        StrmScrapeItem.metadata_json.like('%"identify\\_source":"ai\\_%"', escape="\\"),
        StrmScrapeItem.metadata_json.like('%"identify\\_source": "ai\\_%,%', escape="\\"),
        StrmScrapeItem.metadata_json.like('%"identify\\_source":"ai\\_%,%', escape="\\"),
        StrmScrapeItem.metadata_json.like('%"identify\\_source": "ai\\_%}%', escape="\\"),
        StrmScrapeItem.metadata_json.like('%"identify\\_source":"ai\\_%}%', escape="\\"),
    )
    agg = db.execute(
        select(
            func.count(StrmScrapeItem.id),
            func.coalesce(func.sum(case((StrmScrapeItem.status == "scraped", 1), else_=0)), 0),
            func.coalesce(func.sum(case((StrmScrapeItem.status == "pending", 1), else_=0)), 0),
            func.coalesce(func.sum(case((StrmScrapeItem.status == "failed", 1), else_=0)), 0),
            func.coalesce(func.sum(case((StrmScrapeItem.status == "doubt", 1), else_=0)), 0),
            func.coalesce(func.sum(case((StrmScrapeItem.has_nfo.is_(False), 1), else_=0)), 0),
            func.coalesce(func.sum(case((StrmScrapeItem.locked.is_(True), 1), else_=0)), 0),
            func.coalesce(func.sum(case((ai_meta_cond, 1), else_=0)), 0),
        )
    ).one()
    summary = {
        "total": int(agg[0] or 0),
        "scraped": int(agg[1] or 0),
        "pending": int(agg[2] or 0),
        "failed": int(agg[3] or 0),
        "doubt": int(agg[4] or 0),
        "missing_nfo": int(agg[5] or 0),
        "locked": int(agg[6] or 0),
        "ai_fallback": int(agg[7] or 0),
    }
    return {"total": total, "page": p, "page_size": ps, "summary": summary, "items": rows}


def list_dirs(db: Session) -> list[dict[str, Any]]:
    # v2.55.0: 先在 SQL 按 dir_rel 分组聚合，避免十万级单集行全量回传 Python
    rows = db.execute(
        select(
            StrmScrapeItem.dir_rel,
            func.count(StrmScrapeItem.id),
            func.coalesce(func.sum(case((StrmScrapeItem.has_nfo.is_(False), 1), else_=0)), 0),
            func.coalesce(func.sum(case((StrmScrapeItem.status == "failed", 1), else_=0)), 0),
        ).group_by(StrmScrapeItem.dir_rel)
    ).all()
    buckets: dict[str, dict[str, Any]] = {}
    for dir_rel, cnt_total, cnt_missing, cnt_failed in rows:
        if _is_excluded_rel_path(str(dir_rel or "")):
            continue
        top = (str(dir_rel or "").strip("/").split("/")[0]) if dir_rel else ""
        key = top or "(根目录)"
        entry = buckets.setdefault(key, {"dir": top, "label": key, "total": 0, "missing_nfo": 0, "failed": 0})
        entry["total"] += int(cnt_total or 0)
        entry["missing_nfo"] += int(cnt_missing or 0)
        entry["failed"] += int(cnt_failed or 0)
    return sorted(buckets.values(), key=lambda x: x["dir"])


def _write_single_scrape_files(
    item: StrmScrapeItem,
    *,
    root: Path,
    root_resolved: Path,
    full_strm: Path,
    media_type: str,
    tmdb_id: int,
    details: dict[str, Any],
    overwrite: bool,
    download_images: bool,
    download_episode_thumbs: bool,
    tvshow_written_dirs: set[str] | None,
    artwork_done_dirs: set[str] | None,
    order_resolved: bool = False,
) -> None:
    parent_dir = full_strm.parent
    stem = full_strm.stem
    vtags = identify.parse_variety_tags(item.file_name)
    tmdb_ep = vtags["period_no"] if (isinstance(vtags.get("period_no"), int) and vtags["period_no"] > 0) else item.episode
    proxy_item = SimpleNamespace(
        title=item.title,
        year=item.year,
        season=item.season,
        episode=item.episode,
        tmdb_id=tmdb_id,
        file_name=item.file_name,
        target_name=item.file_name,
        origin_name=item.file_name,
    )
    ep_nfo_name = truncate_component_utf8(f"{stem}.nfo")
    if media_type == "movie":
        is_flat_multi = _is_flat_multi_movie_dir(parent_dir)
        nfo_path = (parent_dir / ep_nfo_name) if is_flat_multi else (parent_dir / "movie.nfo")
        if overwrite or not nfo_path.exists():
            from app.core.path_utils import write_world_readable_bytes

            write_world_readable_bytes(nfo_path, nfo_service.render_movie_nfo(proxy_item, details), stop_at=root_resolved)
        if download_images:
            nfo_service.download_artwork_for_dir(
                parent_dir,
                details,
                overwrite=overwrite,
                stem_prefix=stem if is_flat_multi else None,
            )
        return

    from app.services.strm_scrape.batch_engine import is_season_dir_name

    if not order_resolved:
        details = episode_groups.episode_details(item, details, path=str(full_strm))
    if details.get("episode_group_id"):
        tmdb_ep = item.episode
    show_dir = parent_dir.parent if is_season_dir_name(parent_dir.name) and parent_dir.parent != root_resolved else parent_dir
    show_dir_key = str(show_dir.resolve())
    tvshow_nfo = show_dir / "tvshow.nfo"
    should_write_tvshow = (
        tvshow_written_dirs is None or show_dir_key not in tvshow_written_dirs
    ) and (overwrite or not tvshow_nfo.exists())
    if should_write_tvshow:
        from app.core.path_utils import write_world_readable_bytes

        write_world_readable_bytes(tvshow_nfo, nfo_service.render_tvshow_nfo(proxy_item, details), stop_at=root_resolved)
    if tvshow_written_dirs is not None:
        tvshow_written_dirs.add(show_dir_key)
    ep_nfo = parent_dir / ep_nfo_name
    if overwrite or not ep_nfo.exists():
        from app.core.path_utils import write_world_readable_bytes

        write_world_readable_bytes(ep_nfo, nfo_service.render_episode_nfo(proxy_item, details), stop_at=root_resolved)
    if download_images:
        should_dl_show_art = artwork_done_dirs is None or show_dir_key not in artwork_done_dirs
        if should_dl_show_art:
            nfo_service.download_artwork_for_dir(show_dir, details, overwrite=overwrite)
            if artwork_done_dirs is not None:
                artwork_done_dirs.add(show_dir_key)
        if download_episode_thumbs:
            nfo_service.download_artwork_for_dir(
                parent_dir,
                details,
                overwrite=overwrite,
                download_episode_thumb=True,
                season=item.season,
                episode=item.episode,
                tmdb_episode=tmdb_ep,
                episode_stem=stem,
            )


def _recover_stale_tmdb_detail(
    db: Session,
    item: StrmScrapeItem,
    *,
    media_type: str,
    tmdb_id: int,
) -> tuple[str | None, str, int, dict[str, Any] | None]:
    """当缓存的 TMDB ID 已失效时，为未锁定条目尝试按文件名重搜恢复。"""
    if item.locked:
        item.status = "failed"
        item.error = f"已锁定的 TMDB ID #{int(tmdb_id)} 在 TMDB 无效或已被删除，请手动重匹配"
        return "failed", media_type, tmdb_id, None
    stale_tid = int(tmdb_id)
    fb_res = identify.identify_file(
        db,
        file_name=item.file_name,
        parent_dir=item.dir_rel,
        directory_title=identify.work_title_from_parent(item.dir_rel),
        media_type_hint=media_type or "auto",
        use_tmdb=True,
        ai_enabled=False,
        local_nfo_dir="",
    )
    fb_mt = fb_res.media_type if fb_res.media_type in ("movie", "tv") else media_type
    fb_tid: int | None = None
    if fb_res.tmdb_id:
        try:
            cand_tid = int(fb_res.tmdb_id)
            if cand_tid > 0 and (fb_mt, cand_tid) != (media_type, stale_tid):
                fb_tid = cand_tid
        except (TypeError, ValueError) as exc:
            logger.debug("single scrape stale fallback invalid tmdb_id=%r err=%s", fb_res.tmdb_id, exc)
    details: dict[str, Any] | None = None
    if fb_mt in ("movie", "tv") and fb_tid:
        db.close()
        try:
            configured, details, _uw, _ew, fb_cache_row = get_tmdb_detail_cached(
                db, media_type=fb_mt, tmdb_id=int(fb_tid)  # type: ignore[arg-type]
            )
        except Exception as exc:
            item.status = "failed"
            item.error = f"获取 TMDB 详情失败：{exc}"
            return "failed", media_type, tmdb_id, None
        fb_status, fb_err, _fb_exc = classify_tmdb_detail_result(bool(configured), details, fb_cache_row)
        if fb_status in ("upstream_error", "busy"):
            item.status = "failed"
            item.error = f"获取 TMDB 详情失败：{fb_err or '上游异常或刷新忙，请稍后重试'}"
            return "failed", media_type, tmdb_id, None
        if fb_status == "ok" and isinstance(details, dict):
            item.media_type = fb_mt
            item.tmdb_id = int(fb_tid)
            if fb_res.title:
                item.title = fb_res.title[:500]
            if fb_res.year:
                item.year = fb_res.year
            if fb_res.season is not None:
                item.season = fb_res.season
            if fb_res.episode is not None:
                item.episode = fb_res.episode
            return None, fb_mt, int(fb_tid), details
    item.status = "doubt"
    item.tmdb_id = None
    item.error = f"原 TMDB ID #{stale_tid} 在 TMDB 无效或已删除，按片名重搜仍未命中，请手动重匹配"
    return "failed", media_type, tmdb_id, None


def _scrape_single(
    db: Session,
    item: StrmScrapeItem,
    root: Path,
    *,
    mode: str = "missing_only",
    download_images: bool = True,
    download_episode_thumbs: bool = False,
    tvshow_written_dirs: set[str] | None = None,
    artwork_done_dirs: set[str] | None = None,
    still_current=None,
) -> str:
    """刮削单条 StrmScrapeItem，返回 scraped / skipped / failed。"""
    if mode == "missing_only" and item.has_nfo and item.status == "scraped":
        return "skipped"

    media_type = item.media_type if item.media_type in ("movie", "tv") else None
    tmdb_id = item.tmdb_id
    from app.services.monitor_organize.identify_words import get_global_identify_words
    bindings = episode_groups.scrape_bindings(db, [item], get_global_identify_words(db), root=root)
    db.close()  # 独占的短会话，条目已脱离 ORM，分集组查询前归还读连接
    order = episode_groups.load_scrape_orders(db, bindings).get(item.id)

    # 未锁定且缺 tmdb_id 时，走规则 + TMDB 识别
    if not item.locked or not tmdb_id or not media_type:
        if not tmdb_id or not media_type:
            res = identify.identify_file(
                db,
                file_name=item.file_name,
                parent_dir=item.dir_rel,
                directory_title=identify.work_title_from_parent(item.dir_rel),
                media_type_hint=media_type or "auto",
                use_tmdb=True,
                ai_enabled=False,
            )
            media_type = media_type or (res.media_type if res.media_type in ("movie", "tv") else None)
            if not tmdb_id and res.tmdb_id:
                try:
                    tmdb_id = int(res.tmdb_id)
                except (TypeError, ValueError):
                    tmdb_id = None
            if not item.locked:
                if res.title:
                    item.title = res.title[:500]
                if res.year:
                    item.year = res.year
                if res.season is not None:
                    item.season = res.season
                if res.episode is not None:
                    item.episode = res.episode
            item.media_type = media_type
            item.tmdb_id = tmdb_id

    if media_type not in ("movie", "tv") or not tmdb_id:
        item.status = "doubt"
        item.error = "未能匹配到 TMDB ID 或媒体类型，请手动重匹配"
        return "failed"

    db.close()
    try:
        configured, details, _uw, _ew, cache_row = get_tmdb_detail_cached(
            db, media_type=media_type, tmdb_id=int(tmdb_id)  # type: ignore[arg-type]
        )
    except Exception as exc:
        item.status = "failed"
        item.error = f"获取 TMDB 详情失败：{exc}"
        return "failed"

    stale_recovered = False
    detail_status, detail_err, _detail_exc = classify_tmdb_detail_result(bool(configured), details, cache_row)
    if detail_status == "unconfigured":
        item.status = "failed"
        item.error = "TMDB 未配置，请前往「系统设置 → TMDB 设置」填写 API Key"
        return "failed"
    if detail_status in ("upstream_error", "busy"):
        item.status = "failed"
        item.error = f"获取 TMDB 详情失败：{detail_err or '上游异常或刷新忙，请稍后重试'}"
        return "failed"

    if detail_status == "not_found" or not isinstance(details, dict):
        fail_status, media_type, tmdb_id, recovered_details = _recover_stale_tmdb_detail(
            db, item, media_type=media_type, tmdb_id=int(tmdb_id)
        )
        if fail_status is not None or not isinstance(recovered_details, dict):
            return fail_status or "failed"
        details = recovered_details
        stale_recovered = True

    # 更新索引元数据（若手工锁定但标题为空，仍回填 TMDB 标题避免锁死空标题）
    tmdb_title = str(details.get("title") or details.get("name") or "").strip()
    if not item.locked:
        title = tmdb_title or str(item.title or "").strip()
        if title:
            item.title = title[:500]
        dstr = str(details.get("release_date") or details.get("first_air_date") or "")
        if len(dstr) >= 4 and dstr[:4].isdigit():
            item.year = int(dstr[:4])
    elif not str(item.title or "").strip() and tmdb_title:
        item.title = tmdb_title[:500]
    item.poster_path = str(details.get("poster_path") or "")[:500] or item.poster_path

    db.close()
    # 下载期间用户可能再次重匹配。写文件前及写数据库时分别复核。
    if still_current is not None and not still_current(item.id):
        return "skipped"
    full_strm = (root / item.rel_path).resolve()
    root_resolved = root.resolve()
    if root_resolved not in full_strm.parents:
        item.status = "failed"
        item.error = "路径越界，已拒绝写入"
        return "failed"

    overwrite = (mode == "overwrite") or stale_recovered
    try:
        if order and media_type == "tv":
            details = episode_groups.episode_details(item, details, order=order)
        _write_single_scrape_files(
            item,
            root=root,
            root_resolved=root_resolved,
            full_strm=full_strm, order_resolved=True,
            media_type=media_type,
            tmdb_id=int(tmdb_id),
            details=details,
            overwrite=overwrite,
            download_images=download_images,
            download_episode_thumbs=download_episode_thumbs,
            tvshow_written_dirs=tvshow_written_dirs,
            artwork_done_dirs=artwork_done_dirs,
        )
    except (OSError, episode_groups.EpisodeOrderUnavailable) as exc:
        item.status = "failed"
        item.error = f"写入本地 NFO 失败：{exc}"
        return "failed"

    has_nfo, has_poster = _check_nfo_and_poster(root, item.rel_path, media_type)
    item.has_nfo = has_nfo
    item.has_poster = has_poster
    item.status = "scraped"
    item.error = None
    item.scraped_at = _now()
    from app.services.strm_scrape.ai_assist import extract_identify_source, merge_metadata_identify_source

    existing_src = extract_identify_source(item.metadata_json, status=item.status, tmdb_id=item.tmdb_id)
    keep_src = existing_src if existing_src in ("ai_hit", "manual") else "tmdb"
    base_meta = json.dumps(
        {
            "episode_group_id": details.get("episode_group_id"),
            "overview": str(details.get("overview") or "")[:500],
            "vote_average": details.get("vote_average"),
            "genres": [g.get("name") for g in (details.get("genres") or []) if isinstance(g, dict)][:6],
        },
        ensure_ascii=False,
    )
    item.metadata_json = merge_metadata_identify_source(base_meta, keep_src, preserve_sticky=False)
    return "scraped"


def _enqueue_emby_refresh_for_scraped_dirs(
    root: Path,
    dirs: set[str] | list[str],
    *,
    trigger: str = "strm_scrape_nfo",
) -> bool:
    """v2.58.3: NFO / 海报补全成功后通过 PostIngestPipeline 局部通知 Emby / Jellyfin / Plex 刷新变更作品目录。

    对超过 100 个目录按 100 分批入队，严禁静默截断丢弃。
    """
    clean_dirs = sorted({str(d or "").strip().replace("\\", "/").strip("/") for d in (dirs or ()) if str(d or "").strip()})
    if not clean_dirs:
        return False
    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("XXM_TESTING") == "1":
        return False
    try:
        from app.services.post_ingest_pipeline import PostIngestRequest, post_ingest_pipeline

        any_queued = False
        batch_size = 100
        for idx in range(0, len(clean_dirs), batch_size):
            chunk = clean_dirs[idx : idx + batch_size]
            res = post_ingest_pipeline.enqueue(
                PostIngestRequest(
                    account_id=0,
                    storage_kind="cloud",
                    root_dir=str(root),
                    changed_dirs=chunk,
                    trigger=trigger,
                    want_strm=False,
                    want_sidecar=False,
                    want_nfo=False,
                    want_media_refresh=True,
                    want_cas=False,
                    want_prewarm=False,
                )
            )
            if bool((res or {}).get("queued")):
                any_queued = True
        return any_queued
    except Exception as exc:
        logger.warning("strm_scrape enqueue emby refresh skipped trigger=%s err=%s", trigger, exc)
        return False


def scrape_one(
    db: Session,
    item_id: int,
    *,
    mode: str = "overwrite",
    download_images: bool = True,
    download_episode_thumbs: bool = False,
    notify_emby: bool = True,
    strm_root: str | None = None,
) -> tuple[StrmScrapeItem | None, str]:
    item = db.get(StrmScrapeItem, int(item_id))
    if item is None:
        return None, "not_found"
    root = resolve_strm_root(db, strm_root)
    db.commit()
    outcome = scrape_detached(
        db, [int(item_id)], root, mode=mode, download_images=download_images,
        download_episode_thumbs=download_episode_thumbs,
        refresh_trigger="strm_scrape_single" if notify_emby else None,
    )
    return db.get(StrmScrapeItem, int(item_id), populate_existing=True), outcome


def rematch_item(
    db: Session,
    item_id: int,
    *,
    media_type: str,
    tmdb_id: int,
    title: str | None = None,
    year: int | None = None,
    season: int | None = None,
    episode: int | None = None,
    lock: bool = True,
    rescrape: bool = True,
    download_images: bool = True,
    strm_root: str | None = None,
    apply_to_dir: bool = False,
) -> tuple[StrmScrapeItem | None, str]:
    from app.services.strm_scrape.batch_engine import derive_show_dir_rel, is_season_dir_name

    item = db.get(StrmScrapeItem, int(item_id))
    if item is None:
        return None, "not_found"
    from app.services.monitor_organize.identity_revoke import revoke_identity_cascade
    from app.services.strm_scrape.ai_assist import merge_metadata_identify_source

    def rebind(row):
        revoke_identity_cascade(
            db, file_name=row.file_name, parent_dir=row.dir_rel, strm_rel_path=row.rel_path,
            old_tmdb_id=row.tmdb_id, new_tmdb_id=int(tmdb_id), new_media_type=media_type, new_title=title,
            new_year=year, new_season=row.season, new_episode=row.episode,
        )
        row.media_type, row.tmdb_id = media_type, int(tmdb_id)
        if title and title.strip():
            row.title = title.strip()[:500]
        if year is not None:
            row.year = int(year)
        row.metadata_json = merge_metadata_identify_source(row.metadata_json, "manual", preserve_sticky=False)

    if season is not None:
        item.season = int(season)
    if episode is not None:
        item.episode = int(episode)
    item.locked = bool(lock)
    rebind(item)

    sibling_ids: list[int] = []
    # F-B01: 强制仅 media_type == "tv" 且 show_dir 深度 >= 2 且无非季子目录/电影项时才允许同剧目录扩散，且保护已锁定异作品条目
    effective_apply_to_dir = bool(apply_to_dir) and (media_type == "tv")
    if effective_apply_to_dir:
        raw_dir_rel = str(item.dir_rel or "").strip().replace("\\", "/").strip("/")
        raw_parts = [p for p in raw_dir_rel.split("/") if p]
        show_dir = derive_show_dir_rel(raw_dir_rel)
        show_parts = [p for p in show_dir.split("/") if p]
        if len(raw_parts) >= 2 and len(show_parts) >= 2:
            esc = _escape_like(show_dir)
            candidates = list(
                db.scalars(
                    select(StrmScrapeItem).where(
                        StrmScrapeItem.id != int(item.id),
                        or_(
                            StrmScrapeItem.dir_rel == show_dir,
                            StrmScrapeItem.dir_rel.like(f"{esc}/%", escape="\\"),
                        ),
                    )
                ).all()
            )
            has_unsafe_dir_or_movie = False
            eligible_siblings: list[StrmScrapeItem] = []
            for sib in candidates:
                sib_dir = str(sib.dir_rel or "").strip().replace("\\", "/").strip("/")
                if sib_dir == show_dir:
                    rel_segs: list[str] = []
                elif sib_dir.startswith(f"{show_dir}/"):
                    rel_segs = [seg for seg in sib_dir[len(show_dir) + 1 :].split("/") if seg]
                    if not rel_segs or not all(is_season_dir_name(seg) for seg in rel_segs):
                        has_unsafe_dir_or_movie = True
                        break
                else:
                    continue
                if str(sib.media_type or "").strip().lower() == "movie":
                    has_unsafe_dir_or_movie = True
                    break
                eligible_siblings.append(sib)

            if not has_unsafe_dir_or_movie:
                for sib in eligible_siblings:
                    if bool(sib.locked) and sib.tmdb_id is not None and int(sib.tmdb_id) != int(tmdb_id):
                        continue
                    rebind(sib)
                    sib.locked = bool(sib.locked or lock)
                    sibling_ids.append(int(sib.id))

    outcome = "updated"
    deferred_rescrape = False
    if rescrape:
        root = resolve_strm_root(db, strm_root)
        # 先提交整组身份重绑，释放 BEGIN IMMEDIATE。下载期间不再访问这些受管对象。
        db.commit()
        ids = [int(item_id)] + (sibling_ids if len(sibling_ids) <= 30 else [])
        outcome = scrape_detached(
            db, ids, root, mode="overwrite", download_images=download_images,
            expected_identity=(media_type, int(tmdb_id)), refresh_trigger="strm_scrape_rematch",
        )
        if len(sibling_ids) > 30:
            job_res = submit_scrape_job(
                item_ids=sibling_ids, mode="overwrite", download_images=download_images, strm_root=strm_root,
            )
            deferred_rescrape = bool(isinstance(job_res, dict) and job_res.get("reused"))
        item = db.get(StrmScrapeItem, int(item_id), populate_existing=True)
        if item is None:
            return None, "not_found"
    elif lock and not str(item.title or "").strip():
        db.commit()
        try:
            with Session(db.get_bind(), info={"short_worker_reads": True}) as worker:
                configured, details, *_ = get_tmdb_detail_cached(worker, media_type=media_type, tmdb_id=int(tmdb_id))
            if configured and isinstance(details, dict):
                resolved_title = str(details.get("title") or details.get("name") or "").strip()
                if resolved_title:
                    for sid in [int(item_id), *sibling_ids]:
                        row = db.get(StrmScrapeItem, sid, populate_existing=True, with_for_update=True)
                        if row and row.tmdb_id == tmdb_id and row.media_type == media_type and not row.title:
                            row.title = resolved_title[:500]
        except Exception as exc:
            logger.debug("rematch_item title backfill skipped tmdb_id=%s err=%s", tmdb_id, exc)
    setattr(item, "_applied_count", 1 + len(sibling_ids))
    setattr(item, "_deferred_rescrape", deferred_rescrape)
    db.flush()
    return item, outcome


def _apply_outcomes_to_db(db: Session, rows_by_id: dict[int, StrmScrapeItem], outcomes: Sequence[Any]) -> None:
    """单写者批量将工作组产出回写至 StrmScrapeItem 并以短事务+写锁重试提交。"""
    from app.db.session import with_db_retry

    mutated = [o for o in outcomes if getattr(o, "mutate_db", True)]
    if not mutated:
        return

    def _write_once() -> None:
        for out in mutated:
            row = rows_by_id.get(int(out.item_id))
            if row is None:
                row = db.get(StrmScrapeItem, int(out.item_id))
                if row is None:
                    continue
                rows_by_id[int(out.item_id)] = row
            if out.media_type is not None and not row.locked:
                row.media_type = out.media_type
            if out.clear_tmdb_id and not row.locked:
                row.tmdb_id = None
            elif out.tmdb_id is not None and not row.locked:
                row.tmdb_id = int(out.tmdb_id)
            if out.title is not None and not row.locked:
                row.title = str(out.title)[:500]
            if out.year is not None and not row.locked:
                row.year = int(out.year)
            if out.season is not None and not row.locked:
                row.season = int(out.season)
            if out.episode is not None and not row.locked:
                row.episode = int(out.episode)
            if out.poster_path is not None:
                row.poster_path = str(out.poster_path)[:500]
            if out.has_nfo is not None:
                row.has_nfo = bool(out.has_nfo)
            if out.has_poster is not None:
                row.has_poster = bool(out.has_poster)
            if out.status is not None:
                row.status = str(out.status)
            if out.clear_error:
                row.error = None
            elif out.error is not None:
                row.error = str(out.error)
            if out.metadata_json is not None:
                from app.services.strm_scrape.ai_assist import extract_identify_source, merge_metadata_identify_source

                prev_src = extract_identify_source(row.metadata_json, status=row.status, tmdb_id=row.tmdb_id)
                eff_src = prev_src if prev_src in ("ai_hit", "manual") else "tmdb"
                prev_note: str | None = None
                if row.metadata_json:
                    try:
                        prev_obj = json.loads(row.metadata_json)
                        if isinstance(prev_obj, dict) and prev_obj.get("ai_note"):
                            prev_note = str(prev_obj.get("ai_note"))
                    except (TypeError, ValueError) as exc:
                        logger.debug("preserve prev ai_note skipped: %s", exc)
                row.metadata_json = merge_metadata_identify_source(
                    out.metadata_json,
                    eff_src,
                    ai_note=prev_note,
                    preserve_sticky=False,
                )
            if out.scraped_at is not None:
                row.scraped_at = out.scraped_at
        db.commit()

    try:
        with_db_retry(db, _write_once, attempts=5, base_delay=0.15, module="strm_scrape", action="batch_commit")
    except Exception as commit_exc:
        logger.warning("strm_scrape 批次提交失败，已回滚继续 count=%s err=%s", len(mutated), commit_exc)
        db.rollback()


def _snapshot_item(row: StrmScrapeItem) -> Any:
    from app.services.strm_scrape.batch_engine import ScrapeItemSnap

    return ScrapeItemSnap(
        id=int(row.id),
        rel_path=str(row.rel_path or ""),
        file_name=str(row.file_name or ""),
        dir_rel=str(row.dir_rel or ""),
        media_type=row.media_type,
        title=row.title,
        year=row.year,
        season=row.season,
        episode=row.episode,
        tmdb_id=row.tmdb_id,
        poster_path=row.poster_path,
        status=str(row.status or "pending"),
        locked=bool(row.locked),
        has_nfo=bool(row.has_nfo),
        has_poster=bool(row.has_poster),
    )


def _compute_scrape_eta(
    *,
    started_mono: float,
    done_since_start: int,
    remaining_items: int,
) -> tuple[float, int | None]:
    elapsed = max(0.05, time.monotonic() - started_mono)
    rate = round(done_since_start / elapsed, 2) if done_since_start > 0 else 0.0
    if done_since_start >= 3 and remaining_items > 0 and rate > 0.05:
        return rate, max(1, int(round(remaining_items / rate)))
    if remaining_items <= 0:
        return rate, 0
    return rate, None


def scrape_items(
    db: Session,
    *,
    item_ids: Sequence[int] | None = None,
    dir_prefix: str | None = None,
    statuses: Sequence[str] | None = None,
    only_missing_nfo: bool = False,
    q: str | None = None,
    mode: str = "missing_only",
    download_images: bool = True,
    download_episode_thumbs: bool = False,
    notify_emby: bool = True,
    strm_root: str | None = None,
    concurrency: int = 3,
    tmdb_qps: float = 5.0,
    _lock_preacquired: bool = False,
) -> dict[str, Any]:
    """批量刮削 STRM 库 NFO 与封面（v2.52.0：按作品目录聚合 + 有界并发 + 平滑限速/429退避 + 安全暂停续刮）。"""
    batch = _ScrapeBatch(db, strm_root)
    try:
        batch._prepare(db, item_ids, dir_prefix, statuses, only_missing_nfo, q, mode, concurrency, tmdb_qps)
        busy = batch._begin(_lock_preacquired, mode)
        if busy:
            return busy
        batch._scrape(db, dir_prefix, mode, download_images, download_episode_thumbs)
    except Exception as exc:
        batch.failed_exc_msg = f"刮削异常中断：{exc}"
        raise
    finally:
        batch._finish(_lock_preacquired)
    return batch._summary(db, mode, notify_emby, dir_prefix)


class _ScrapeBatch:
    """Batch state is private to the calling worker and its progress callback."""

    def __init__(self, db, strm_root):
        self.root = resolve_strm_root(db, strm_root)
        self.started_mono = time.monotonic()
        self.running_acquired = False
        self.total_count = 0
        self.work_groups: list[Any] = []
        self.scraped = 0
        self.skipped = 0
        self.failed = 0
        self.scraped_dirs: set[str] = set()
        self.works_done = 0
        self.processed = 0
        self.done_since_start = 0
        self.tmdb_cache_hits = 0
        self.tmdb_api_calls = 0
        self.stopped = False
        self.eff_workers = 1
        self.pacer: Any = None
        self.failed_exc_msg = ""

    def _prepare(self, db, item_ids, dir_prefix, statuses, only_missing_nfo, q, mode, concurrency, tmdb_qps):
        from app.services.strm_scrape.batch_engine import derive_show_dir_rel, group_scrape_items_by_work
        from app.services._parts_b7_fix3 import budgets, scrape

        query = scrape.batch_query(db, item_ids, dir_prefix, statuses, only_missing_nfo, q)
        self.rows = []
        if query is not None:
            statement, limit = query
            for row in db.scalars(statement):
                if len(self.rows) >= limit:
                    budgets.refuse(f"刮削索引已变化，本次超过 {limit:,} 条，请分页选择文件")
                self.rows.append(row)
        self.rows_by_id: dict[int, StrmScrapeItem] = {int(r.id): r for r in self.rows}
        # 提前快照每个 item_id 对应的 dir_rel（纯内存），避免批后 commit 过期 ORM 触发 N+1 查询
        self.dir_rel_by_id: dict[int, str] = {int(r.id): str(r.dir_rel or "").strip() for r in self.rows}

        # 在 missing_only 模式下，直接按内存快速过滤已有 NFO 且已刮削项（续刮秒跳过已完成项，零 DB 写事务）
        # P1-R11 (M-24): 按同目录全部非剧集项总数判定扁平多片目录，避免定向/增量仅剩 1 部未刮时误退化写 movie.nfo
        self.already_skipped = 0
        self.pending_snaps = []
        self.sibling_tmdb_by_dir: dict[str, tuple[str, int]] = {}
        all_movie_dir_totals: dict[str, int] = {}
        targeted_query = bool(item_ids or statuses or only_missing_nfo or (q and str(q).strip()))
        affected_movie_dirs: set[str] = set()
        for row in self.rows:
            if row.tmdb_id and row.media_type in ("movie", "tv") and row.dir_rel:
                sdir = derive_show_dir_rel(row.dir_rel)
                if sdir:
                    self.sibling_tmdb_by_dir.setdefault(sdir, (str(row.media_type), int(row.tmdb_id)))
            is_tv_row = (
                row.media_type == "tv"
                or row.episode is not None
                or row.season is not None
            )
            if not is_tv_row:
                dkey_all = str(row.dir_rel or "").strip().replace("\\", "/").strip("/")
                all_movie_dir_totals[dkey_all] = all_movie_dir_totals.get(dkey_all, 0) + 1
                if targeted_query and dkey_all:
                    affected_movie_dirs.add(dkey_all)
            if mode == "missing_only" and row.has_nfo and row.status == "scraped":
                self.already_skipped += 1
                continue
            self.pending_snaps.append(_snapshot_item(row))

        if targeted_query and affected_movie_dirs:
            dir_list = list(affected_movie_dirs)
            for idx_c in range(0, len(dir_list), 200):
                chunk = dir_list[idx_c : idx_c + 200]
                dir_cnt_rows = db.execute(
                    select(StrmScrapeItem.dir_rel, func.count(StrmScrapeItem.id))
                    .where(
                        StrmScrapeItem.dir_rel.in_(chunk),
                        or_(StrmScrapeItem.media_type.is_(None), StrmScrapeItem.media_type != "tv"),
                        StrmScrapeItem.episode.is_(None),
                    )
                    .group_by(StrmScrapeItem.dir_rel)
                ).all()
                for drel, dcnt in dir_cnt_rows:
                    dkey_db = str(drel or "").strip().replace("\\", "/").strip("/")
                    all_movie_dir_totals[dkey_db] = max(all_movie_dir_totals.get(dkey_db, 0), int(dcnt or 0))

        self.work_groups = group_scrape_items_by_work(self.pending_snaps, dir_movie_totals=all_movie_dir_totals)
        self.total_count = len(self.rows)
        self.skipped = self.already_skipped
        self.processed = self.already_skipped

        # 内存 SQLite 使用单线程。无论并发数，网络阶段都不能借用外层写会话。
        self.bind = db.get_bind()
        url = getattr(self.bind, "url", None)
        is_memory_db = self.bind.dialect.name == "sqlite" and getattr(url, "database", None) in (None, "", ":memory:")
        self.eff_workers = 1 if (is_memory_db or len(self.work_groups) <= 1) else max(1, min(6, int(concurrency or 3)))
        self.eff_qps = max(0.5, min(12.0, float(tmdb_qps or 5.0)))

    def _begin(self, _lock_preacquired, mode):
        with _STATE_LOCK:
            if not _lock_preacquired and _PROGRESS["running"]:
                return {
                    "ok": False,
                    "already_running": True,
                    "stopped": False,
                    "total": int(_PROGRESS.get("total") or 0),
                    "scraped": int(_PROGRESS.get("scraped") or 0),
                    "skipped": int(_PROGRESS.get("skipped") or 0),
                    "failed": int(_PROGRESS.get("failed") or 0),
                    "message": "已有刮削任务正在运行中，请稍候或先安全暂停当前任务",
                }
            if not _lock_preacquired:
                _STOP_EVENT.clear()
            init_pct = 100 if self.total_count == 0 else min(99, int(round(100 * (self.already_skipped / self.total_count))))
            _PROGRESS.update(
                {
                    "running": True,
                    "paused": False,
                    "pause_requested": False,
                    "stopped": False,
                    "stage": "scraping",
                    "total": self.total_count,
                    "processed": self.already_skipped,
                    "scraped": 0,
                    "skipped": self.already_skipped,
                    "failed": 0,
                    "works_total": len(self.work_groups),
                    "works_done": 0,
                    "percent": init_pct,
                    "rate_per_sec": 0.0,
                    "eta_seconds": 0 if not self.work_groups else None,
                    "elapsed_sec": 0.0,
                    "tmdb_cache_hits": 0,
                    "tmdb_api_calls": 0,
                    "rate_limited_events": 0,
                    "workers": self.eff_workers,
                    "tmdb_qps": self.eff_qps,
                    "current": "",
                    "started_at": _PROGRESS.get("started_at") if _lock_preacquired and _PROGRESS.get("started_at") else _now_iso_z(),
                    "finished_at": None,
                    "message": (
                        f"准备补全 {len(self.pending_snaps)} 个文件（合并为 {len(self.work_groups)} 部作品，已秒跳过 {self.already_skipped} 个已有 NFO）"
                        if self.work_groups
                        else f"全部 {self.total_count} 个 STRM 均已有 NFO，无需补全"
                    ),
                    "_started_mono": _PROGRESS.get("_started_mono") if _lock_preacquired and _PROGRESS.get("_started_mono") else self.started_mono,
                    "_finished_mono": 0.0,
                }
            )
            self.running_acquired = True

    def _scrape(self, db, dir_prefix, mode, download_images, download_episode_thumbs):
        from app.services import task_heartbeat
        from app.services.monitor_organize.identify_words import get_global_identify_words
        from app.services.strm_scrape.batch_engine import AdaptiveTmdbPacer, derive_show_dir_rel, process_work_group as process_group
        try:
            global_words = get_global_identify_words(db)
        except Exception as exc:
            logger.debug("preload global_identify_words skipped: %s", exc)
            global_words = []

        bindings = episode_groups.scrape_bindings(db, self.rows, global_words, root=self.root)
        # 释放外层读事务，避免多线程工作期间持 SQLite 共享读锁
        try:
            db.commit()
        except Exception as cm_exc:
            logger.debug("scrape_items pre-run commit rollback: %s", cm_exc)
            db.rollback()

        from functools import partial
        orders = episode_groups.load_scrape_orders(db, bindings)
        process_work_group = partial(episode_groups.ordered_work_group, orders=orders, process=process_group)

        def _on_cooldown(cooldown_s: float, eff_rate: float, rl_count: int) -> None:
            with _STATE_LOCK:
                _PROGRESS["stage"] = "cooling_down"
                _PROGRESS["rate_limited_events"] = rl_count
                _PROGRESS["tmdb_qps"] = eff_rate
                _PROGRESS["message"] = f"TMDB 触发 429 限流，已自适应降速至 {eff_rate} req/s 并冷却 {int(round(cooldown_s))} 秒后自动继续..."

        self.pacer = AdaptiveTmdbPacer(qps=self.eff_qps, min_qps=1.0, on_cooldown=_on_cooldown)
        shared_lock = threading.Lock()
        detail_mem_cache: dict[tuple[str, int], tuple[bool, dict[str, Any] | None]] = {}
        artwork_done_dirs: set[str] = set()
        tvshow_written_dirs: set[str] = set()
        worker_session_factory = sessionmaker(bind=self.bind, autoflush=False, expire_on_commit=False,
                                              info={"short_worker_reads": True})

        self.work_started_mono, self.failed_samples = time.monotonic(), []
        self.duration_started = time.perf_counter()

        def _absorb_group_result(group_key_label: str, g_res: dict[str, Any], hb: Any) -> None:
            outcomes = g_res.get("outcomes") or []
            _apply_outcomes_to_db(db, self.rows_by_id, outcomes)
            self.tmdb_cache_hits += int(g_res.get("cache_hits") or 0)
            self.tmdb_api_calls += int(g_res.get("api_calls") or 0)
            if g_res.get("stopped"):
                self.stopped = True
            last_rel = group_key_label
            for out in outcomes:
                last_rel = out.rel_path or last_rel
                self.processed += 1
                self.done_since_start += 1
                if out.outcome == "scraped":
                    self.scraped += 1
                    raw_d = self.dir_rel_by_id.get(int(out.item_id), "")
                    if raw_d:
                        self.scraped_dirs.add(derive_show_dir_rel(raw_d) or raw_d)
                elif out.outcome == "skipped":
                    self.skipped += 1
                else:
                    self.failed += 1
                    if len(self.failed_samples) < 10:
                        self.failed_samples.append({"rel_path": str(out.rel_path or "")[:180], "error": str(getattr(out, "error", "") or "未匹配")[:160]})
            if not g_res.get("stopped"):
                self.works_done += 1

            remaining = max(0, self.total_count - self.processed)
            rate, eta_sec = _compute_scrape_eta(
                started_mono=self.work_started_mono,
                done_since_start=self.done_since_start,
                remaining_items=remaining,
            )
            pct = 100 if self.total_count <= 0 else min(99 if remaining > 0 else 100, int(round(100 * (self.processed / self.total_count))))
            msg = (
                f"正在补全 NFO：{self.processed}/{self.total_count}（作品 {self.works_done}/{len(self.work_groups)} · "
                f"成功 {self.scraped} / 跳过 {self.skipped} / 失败 {self.failed}）"
            )
            with _STATE_LOCK:
                if not _PROGRESS.get("pause_requested"):
                    _PROGRESS["stage"] = "scraping"
                    _PROGRESS["message"] = msg
                _PROGRESS["processed"] = self.processed
                _PROGRESS["scraped"] = self.scraped
                _PROGRESS["skipped"] = self.skipped
                _PROGRESS["failed"] = self.failed
                _PROGRESS["works_done"] = self.works_done
                _PROGRESS["percent"] = pct
                _PROGRESS["rate_per_sec"] = rate
                _PROGRESS["eta_seconds"] = eta_sec
                _PROGRESS["tmdb_cache_hits"] = self.tmdb_cache_hits
                _PROGRESS["tmdb_api_calls"] = self.tmdb_api_calls
                _PROGRESS["rate_limited_events"] = self.pacer.rate_limited_events
                _PROGRESS["tmdb_qps"] = self.pacer.effective_qps
                _PROGRESS["current"] = last_rel
            hb.beat(
                stage="scraping",
                progress=msg,
                done=self.processed,
                total=self.total_count,
            )

        with task_heartbeat.start_task(
            "strm_scrape:batch",
            kind="strm_scrape",
            module="strm_scrape",
            action=f"scrape:{mode}",
            name=f"STRM 批量刮削（{dir_prefix or '全部'}）",
            stage="scraping",
            progress=f"准备刮削 {len(self.pending_snaps)} 项（{len(self.work_groups)} 部作品）",
            timeout_seconds=1800.0,
        ) as hb:
            process_work_group = partial(
                process_work_group, root=self.root, mode=mode, download_images=download_images,
                download_episode_thumbs=download_episode_thumbs, pacer=self.pacer, shared_lock=shared_lock,
                detail_mem_cache=detail_mem_cache, artwork_done_dirs=artwork_done_dirs,
                tvshow_written_dirs=tvshow_written_dirs, sibling_tmdb_by_dir=self.sibling_tmdb_by_dir,
                global_words=global_words, stop_event=_STOP_EVENT, session_factory=worker_session_factory,
                get_detail_fn=get_tmdb_detail_cached, check_nfo_poster_fn=_check_nfo_and_poster,
            )
            if self.eff_workers <= 1:
                for grp in self.work_groups:
                    if _STOP_EVENT.is_set():
                        self.stopped = True
                        break
                    with _STATE_LOCK:
                        _PROGRESS["current"] = grp.items[0].rel_path if grp.items else grp.show_dir_rel
                    g_res = process_work_group(grp, caller_db=None)
                    _absorb_group_result(grp.show_dir_rel, g_res, hb)
                    if self.stopped or _STOP_EVENT.is_set():
                        self.stopped = True
                        break
            else:
                # 滑动窗口提交（最多 eff_workers * 2 个在途作品组），确保点击「安全暂停」1-2 秒内响应
                max_inflight = self.eff_workers * 2
                group_iter = iter(self.work_groups)
                inflight: dict[Future[dict[str, Any]], str] = {}
                with ThreadPoolExecutor(max_workers=self.eff_workers, thread_name_prefix="strm_nfo") as pool:
                    def _refill() -> None:
                        while len(inflight) < max_inflight and not _STOP_EVENT.is_set():
                            grp = next(group_iter, None)
                            if grp is None:
                                break
                            fut = pool.submit(process_work_group, grp, caller_db=None)
                            inflight[fut] = grp.show_dir_rel or (grp.items[0].rel_path if grp.items else grp.key)

                    _refill()
                    while inflight:
                        done_set, _ = futures_wait(list(inflight.keys()), return_when=FIRST_COMPLETED)
                        for fut in done_set:
                            label = inflight.pop(fut)
                            try:
                                g_res = fut.result()
                            except Exception as exc:
                                logger.warning("strm_scrape work group worker exception label=%s err=%s", label, exc)
                                g_res = {"outcomes": [], "cache_hits": 0, "api_calls": 0, "stopped": False}
                            _absorb_group_result(label, g_res, hb)
                        if _STOP_EVENT.is_set():
                            self.stopped = True
                        else:
                            _refill()

            if _STOP_EVENT.is_set():
                self.stopped = True
            hb.beat(
                stage="paused" if self.stopped else "done",
                progress=(
                    f"已安全暂停（已处理 {self.processed}/{self.total_count} · 成功 {self.scraped} / 跳过 {self.skipped} / 失败 {self.failed}）"
                    if self.stopped
                    else f"刮削完成（成功 {self.scraped} / 跳过 {self.skipped} / 失败 {self.failed}）"
                ),
                done=self.processed,
                total=self.total_count,
            )

    def _finish(self, _lock_preacquired):
        if self.running_acquired or _lock_preacquired:
            nfo_service.close_all_image_sessions()
            final_pct = (
                (100 if self.total_count <= 0 else min(99, int(round(100 * (self.processed / self.total_count)))))
                if (self.stopped or self.failed_exc_msg)
                else 100
            )
            if self.failed_exc_msg:
                final_msg = self.failed_exc_msg
            elif self.stopped:
                final_msg = (
                    f"已安全暂停（已完成 {self.processed}/{self.total_count}：成功 {self.scraped} / 跳过 {self.skipped} / 失败 {self.failed}，下次点击继续可直接续刮）"
                )
            else:
                final_msg = (
                    f"刮削完成（共 {self.total_count} 项 / {len(self.work_groups)} 部作品：成功 {self.scraped} / 跳过 {self.skipped} / 失败 {self.failed}）"
                )
            with _STATE_LOCK:
                _PROGRESS["running"] = False
                _PROGRESS["paused"] = bool(self.stopped)
                _PROGRESS["pause_requested"] = False
                _PROGRESS["stopped"] = bool(self.stopped)
                _PROGRESS["stage"] = "failed" if self.failed_exc_msg else ("paused" if self.stopped else "done")
                _PROGRESS["processed"] = self.processed
                _PROGRESS["scraped"] = self.scraped
                _PROGRESS["skipped"] = self.skipped
                _PROGRESS["failed"] = self.failed
                _PROGRESS["works_done"] = self.works_done
                _PROGRESS["percent"] = final_pct
                _PROGRESS["eta_seconds"] = None if (self.stopped or self.failed_exc_msg) else 0
                _PROGRESS["current"] = ""
                _PROGRESS["finished_at"] = _now_iso_z()
                _PROGRESS["_finished_mono"] = time.monotonic()
                _PROGRESS["message"] = final_msg

    def _summary(self, db, mode, notify_emby, dir_prefix):
        emby_refresh_queued = False
        if notify_emby and self.scraped > 0 and self.scraped_dirs:
            emby_refresh_queued = bool(_enqueue_emby_refresh_for_scraped_dirs(self.root, self.scraped_dirs, trigger="strm_scrape_nfo"))
            if emby_refresh_queued:
                with _STATE_LOCK:
                    if not _PROGRESS.get("running") and _PROGRESS.get("message"):
                        _PROGRESS["message"] = f"{_PROGRESS['message']} · 已通知 Emby 局部刷新 {len(self.scraped_dirs)} 个目录"

        duration_ms = max(0, int(round((time.perf_counter() - self.duration_started) * 1000)))
        res_out = {
            "ok": self.failed == 0, "stopped": self.stopped, "paused": self.stopped, "total": self.total_count, "processed": self.processed,
            "works_total": len(self.work_groups), "works_done": self.works_done, "scraped": self.scraped, "skipped": self.skipped, "failed": self.failed,
            "duration_ms": duration_ms, "failed_samples": self.failed_samples, "emby_refresh_queued": emby_refresh_queued,
            "tmdb_cache_hits": self.tmdb_cache_hits, "tmdb_api_calls": self.tmdb_api_calls,
            "rate_limited_events": self.pacer.rate_limited_events if self.pacer is not None else 0,
            "workers": self.eff_workers, "message": get_progress()["message"],
        }
        try:
            from app.services import operation_logs

            op_status = "stopped" if self.stopped else ("success" if self.failed == 0 else ("partial" if (self.scraped > 0 or self.skipped > 0) else "failed"))
            operation_logs.write_operation_log(
                db, module="strm_scrape", action=f"scrape:{mode}", status=op_status, trigger="scrape",
                target_type="strm_scrape", summary=res_out["message"], detail=res_out, duration_ms=duration_ms,
            )
        except Exception as _exc:
            logger.warning("handled exception at services/strm_scrape/scraper.py:operation_log: %s", _exc)
        return res_out


def submit_scrape_job(
    *,
    item_ids: Sequence[int] | None = None,
    dir_prefix: str | None = None,
    statuses: Sequence[str] | None = None,
    only_missing_nfo: bool = False,
    q: str | None = None,
    mode: str = "missing_only",
    download_images: bool = True,
    download_episode_thumbs: bool = False,
    notify_emby: bool = True,
    auto_refresh_index: bool = False,
    concurrency: int = 3,
    tmdb_qps: float = 5.0,
    strm_root: str | None = None,
) -> dict[str, Any]:
    """提交后台异步 STRM NFO 补全作业（归口 BackgroundJobManager("nfo_backfill")，彻底消除大库 HTTP 超时并支持实时进度与暂停续刮）。"""
    from app.db.session import SessionLocal
    from app.services.background_jobs import JobContext, background_job_manager

    eff_workers = max(1, min(6, int(concurrency or 3)))
    eff_qps = max(0.5, min(12.0, float(tmdb_qps or 5.0)))
    now_iso = _now_iso_z()
    now_mono = time.monotonic()

    with _STATE_LOCK:
        if _PROGRESS["running"]:
            snap = {k: v for k, v in _PROGRESS.items() if not k.startswith("_")}
            return {
                "ok": True,
                "async": True,
                "reused": True,
                "message": "已有 NFO 补全任务正在后台运行，已自动接入实时进度",
                "progress": snap,
            }
        _STOP_EVENT.clear()
        _PROGRESS.update(
            {
                "running": True,
                "paused": False,
                "pause_requested": False,
                "stopped": False,
                "stage": "indexing" if auto_refresh_index else "scraping",
                "total": 0,
                "processed": 0,
                "scraped": 0,
                "skipped": 0,
                "failed": 0,
                "works_total": 0,
                "works_done": 0,
                "percent": 1,
                "rate_per_sec": 0.0,
                "eta_seconds": None,
                "elapsed_sec": 0.0,
                "tmdb_cache_hits": 0,
                "tmdb_api_calls": 0,
                "rate_limited_events": 0,
                "workers": eff_workers,
                "tmdb_qps": eff_qps,
                "current": "",
                "started_at": now_iso,
                "finished_at": None,
                "message": "正在扫描本地 .strm 索引..." if auto_refresh_index else "正在启动后台 NFO 补全任务...",
                "_started_mono": now_mono,
                "_finished_mono": 0.0,
            }
        )

    def _runner(_ctx: JobContext) -> None:
        ran_scrape = False
        try:
            with SessionLocal() as bg_db:
                if auto_refresh_index:
                    idx_res = refresh_index(bg_db, strm_root=strm_root, report_progress=True)
                    bg_db.commit()
                    if idx_res.get("stopped") or _STOP_EVENT.is_set():
                        with _STATE_LOCK:
                            _PROGRESS["running"] = False
                            _PROGRESS["paused"] = True
                            _PROGRESS["pause_requested"] = False
                            _PROGRESS["stopped"] = True
                            _PROGRESS["stage"] = "paused"
                            _PROGRESS["finished_at"] = _now_iso_z()
                            _PROGRESS["_finished_mono"] = time.monotonic()
                            _PROGRESS["message"] = idx_res.get("message") or "已安全暂停（索引阶段已停止，下次可继续）"
                        return
                ran_scrape = True
                scrape_items(
                    bg_db,
                    item_ids=item_ids,
                    dir_prefix=dir_prefix,
                    statuses=statuses,
                    only_missing_nfo=bool(only_missing_nfo),
                    q=q,
                    mode=mode,
                    download_images=download_images,
                    download_episode_thumbs=download_episode_thumbs,
                    notify_emby=bool(notify_emby),
                    strm_root=strm_root,
                    concurrency=eff_workers,
                    tmdb_qps=eff_qps,
                    _lock_preacquired=True,
                )
                bg_db.commit()
        except Exception as exc:
            logger.exception("async strm_scrape job failed")
            with _STATE_LOCK:
                if _PROGRESS["running"]:
                    _PROGRESS["running"] = False
                    _PROGRESS["pause_requested"] = False
                    _PROGRESS["stage"] = "failed"
                    _PROGRESS["finished_at"] = _now_iso_z()
                    _PROGRESS["_finished_mono"] = time.monotonic()
                    _PROGRESS["message"] = f"NFO 补全运行异常：{exc}"
            raise

    def _on_queued_cancel() -> None:
        # F-M10: 作业在 BackgroundJobManager 排队阶段被取消时复位 running，杜绝 _PROGRESS["running"] 持续死锁
        with _STATE_LOCK:
            if _PROGRESS["running"]:
                _PROGRESS["running"] = False
                _PROGRESS["paused"] = True
                _PROGRESS["pause_requested"] = False
                _PROGRESS["stopped"] = True
                _PROGRESS["stage"] = "paused"
                _PROGRESS["current"] = ""
                _PROGRESS["finished_at"] = _now_iso_z()
                _PROGRESS["_finished_mono"] = time.monotonic()
                _PROGRESS["message"] = "NFO 补全任务已在排队阶段取消"

    try:
        job_info = background_job_manager.submit(
            "nfo_backfill",
            _runner,
            name=f"STRM NFO 补全（{dir_prefix or '全部'}）",
            max_concurrency=1,
            stoppable=True,
            cancel_event=_STOP_EVENT,
            on_cancel=_on_queued_cancel,
        )
    except Exception:
        with _STATE_LOCK:
            _PROGRESS["running"] = False
            _PROGRESS["stage"] = "idle"
            _PROGRESS["finished_at"] = _now_iso_z()
            _PROGRESS["_finished_mono"] = time.monotonic()
        raise

    return {
        "ok": True,
        "async": True,
        "reused": False,
        "job_id": job_info.get("job_id") if isinstance(job_info, dict) else None,
        "message": "已启动后台 NFO 补全任务，可在当前页面查看实时进度并随时安全暂停",
        "progress": get_progress(),
    }


def scan_orphans(db: Session, *, strm_root: str | None = None) -> list[dict[str, Any]]:
    """扫描 StrmRootDir 下的孤立元数据文件（没有对应 .strm 的 .nfo / poster.jpg / fanart.jpg / -thumb.jpg）。"""
    root = resolve_strm_root(db, strm_root)
    if not root.is_dir():
        return []

    # 统计每个目录下（含子目录）是否存在任意 .strm，以及本目录内每个 .strm 的 stem
    dirs_with_strm_in_subtree: set[Path] = set()
    stems_by_dir: dict[Path, set[str]] = {}
    for current, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d and not _is_excluded_rel_segment(d))
        cur_path = Path(current)
        for name in filenames:
            if name.lower().endswith(".strm"):
                stems_by_dir.setdefault(cur_path, set()).add(Path(name).stem.lower())
                p = cur_path
                while True:
                    dirs_with_strm_in_subtree.add(p)
                    if p == root or p.parent == p:
                        break
                    p = p.parent

    orphans: list[dict[str, Any]] = []
    for current, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d and not _is_excluded_rel_segment(d))
        cur_path = Path(current)
        dir_stems = stems_by_dir.get(cur_path, set())
        has_any_strm = cur_path in dirs_with_strm_in_subtree
        for name in sorted(filenames):
            low = name.lower()
            full = cur_path / name
            rel_posix = full.relative_to(root).as_posix()
            if _is_excluded_rel_path(rel_posix):
                continue
            is_orphan = False
            reason = ""
            if low in _ORPHAN_META_NAMES:
                if not has_any_strm:
                    is_orphan = True
                    reason = "目录及其子目录下无任何 .strm 文件"
            elif low.endswith(".nfo"):
                if Path(name).stem.lower() not in dir_stems:
                    is_orphan = True
                    reason = "缺少对应的同名 .strm 文件"
            elif low.endswith("-thumb.jpg"):
                base_stem = name[: -len("-thumb.jpg")].lower()
                if base_stem not in dir_stems:
                    is_orphan = True
                    reason = "缺少对应的分集 .strm 文件"
            if is_orphan:
                try:
                    size = int(full.stat().st_size)
                except OSError:
                    size = 0
                orphans.append(
                    {
                        "rel_path": rel_posix,
                        "size": size,
                        "reason": reason,
                    }
                )
    return orphans


def _is_allowed_orphan_meta_name(name: str) -> bool:
    low = str(name or "").strip().lower()
    return low in _ORPHAN_META_NAMES or low.endswith(".nfo") or low.endswith("-thumb.jpg")


def clean_orphans(
    db: Session,
    *,
    rel_paths: Sequence[str] | None = None,
    strm_root: str | None = None,
) -> dict[str, Any]:
    """安全删除孤立元数据文件（严格限制在 StrmRootDir 内部、禁止符号链接、仅允许元数据后缀、禁止删除备份/隐藏目录）。"""
    root = resolve_strm_root(db, strm_root).resolve()
    candidates = list(rel_paths) if rel_paths else [row["rel_path"] for row in scan_orphans(db, strm_root=str(root))]
    deleted = 0
    failed: list[str] = []
    for rel in candidates:
        cleaned = str(rel or "").strip().replace("\\", "/").lstrip("/")
        if not cleaned or ".." in cleaned.split("/") or _is_excluded_rel_path(cleaned):
            failed.append(cleaned)
            continue
        raw_target = root / cleaned
        if raw_target.is_symlink() or not _is_allowed_orphan_meta_name(raw_target.name):
            failed.append(cleaned)
            continue
        target = raw_target.resolve()
        if root not in target.parents or not target.is_file():
            continue
        try:
            target.unlink()
            deleted += 1
        except OSError:
            failed.append(cleaned)
    return {"ok": not failed, "deleted": deleted, "failed": failed}
