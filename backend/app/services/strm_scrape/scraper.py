"""独立 STRM 库 NFO 刮削器：扫盘建索引、批量/单条刮削（含演员/海报/背景图/分集图）、手动重匹配锁定、孤立元数据清理。"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import threading
from types import SimpleNamespace
from typing import Any, Sequence

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.models.strm_scrape import StrmScrapeItem
from app.services.media_post import nfo as nfo_service
from app.services.media_post.strm import DEFAULT_STRM_ROOT_DIR, load_strm_config_snapshot
from app.services.monitor_organize import identify
from app.services.tmdb_cache import get_tmdb_detail_cached

logger = logging.getLogger(__name__)

# 运行态进度与协同停止信号
_STATE_LOCK = threading.Lock()
_STOP_EVENT = threading.Event()
_PROGRESS: dict[str, Any] = {
    "running": False,
    "total": 0,
    "processed": 0,
    "scraped": 0,
    "skipped": 0,
    "failed": 0,
    "current": "",
    "started_at": None,
    "finished_at": None,
    "message": "",
}

_ORPHAN_META_NAMES = {"movie.nfo", "tvshow.nfo", "poster.jpg", "fanart.jpg"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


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
        return dict(_PROGRESS)


def request_stop() -> bool:
    with _STATE_LOCK:
        if not _PROGRESS["running"]:
            return False
        _STOP_EVENT.set()
        return True


def _check_nfo_and_poster(root: Path, rel_path: str, media_type: str | None) -> tuple[bool, bool]:
    full = root / rel_path
    stem = full.stem
    parent = full.parent
    has_poster = (parent / "poster.jpg").exists() or (parent.parent / "poster.jpg").exists()
    if media_type == "movie":
        has_nfo = (parent / "movie.nfo").exists() or (parent / f"{stem}.nfo").exists()
    elif media_type == "tv":
        has_nfo = (parent / f"{stem}.nfo").exists()
    else:
        has_nfo = (
            (parent / f"{stem}.nfo").exists()
            or (parent / "movie.nfo").exists()
            or (parent / "tvshow.nfo").exists()
        )
    return has_nfo, has_poster


def _load_lsdir_fid_index(db: Session) -> tuple[dict[str, str], dict[str, str]]:
    """从 drive_account_lsdir_cache 构建 (规范化路径 -> fid, 去扩展名路径 -> fid) 索引。"""
    from app.models.drive_account import DriveAccount
    from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache

    by_full: dict[str, str] = {}
    by_stem: dict[str, str] = {}
    try:
        acc_names = {
            int(aid): str(aname or "").strip()
            for aid, aname in db.execute(select(DriveAccount.id, DriveAccount.name)).all()
        }
        rows = db.execute(
            select(
                DriveAccountLsdirCache.account_id,
                DriveAccountLsdirCache.full_path,
                DriveAccountLsdirCache.fid,
            ).where(DriveAccountLsdirCache.is_dir.is_(False))
        ).all()
        for aid, full_path, fid in rows:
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
    except Exception as exc:
        logger.debug("_load_lsdir_fid_index skipped: %s", exc)
    return by_full, by_stem


def _resolve_strm_source_fid(
    strm_path: Path,
    rel: str,
    by_full: dict[str, str],
    by_stem: dict[str, str],
) -> str | None:
    """尝试从 .strm 内容 URL 或 lsdir 缓存解析对应云盘文件的稳定 fid。"""
    from urllib.parse import parse_qs, unquote, urlparse

    try:
        raw_line = strm_path.read_text(encoding="utf-8", errors="ignore").strip().splitlines()
        url_text = raw_line[0].strip() if raw_line else ""
    except OSError as exc:
        logger.debug("read strm for fid skipped path=%s: %s", strm_path, exc)
        url_text = ""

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


def refresh_index(db: Session, *, strm_root: str | None = None) -> dict[str, Any]:
    """扫描 StrmRootDir 下的所有 .strm 文件并同步到 strm_scrape_items 索引表。

    v2.42.0: 关联 `source_fid`；当同一云盘文件被改名/移动重建 `.strm` 时，按 `source_fid` 原地迁移行，
    完整保留用户已锁定的 `locked` / `tmdb_id` / 季集等刮削元数据。
    """
    root = resolve_strm_root(db, strm_root)
    if not root.is_dir():
        return {"ok": True, "root": str(root), "total": 0, "added": 0, "updated": 0, "removed": 0, "message": f"STRM 目录不存在：{root}"}

    by_full, by_stem = _load_lsdir_fid_index(db)

    # 第一遍：收集磁盘上所有 .strm 相对路径与其 source_fid
    discovered: list[tuple[str, str, str, str | None]] = []
    found_paths: set[str] = set()
    for current, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            if not name.lower().endswith(".strm"):
                continue
            full = Path(current) / name
            rel = full.relative_to(root).as_posix()
            dir_rel = Path(rel).parent.as_posix()
            if dir_rel == ".":
                dir_rel = ""
            found_paths.add(rel)
            src_fid = _resolve_strm_source_fid(full, rel, by_full, by_stem)
            discovered.append((rel, name, dir_rel, src_fid))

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

    existing_map = {
        row.rel_path: row
        for row in db.scalars(select(StrmScrapeItem)).all()
    }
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
            changed = False
            if src_fid and row.source_fid != src_fid:
                row.source_fid = src_fid
                changed = True
            if row.has_nfo != has_nfo:
                row.has_nfo = has_nfo
                changed = True
            if row.has_poster != has_poster:
                row.has_poster = has_poster
                changed = True
            if not row.locked and has_nfo and row.status == "pending":
                row.status = "scraped"
                changed = True
            elif not has_nfo and row.status == "scraped":
                row.status = "pending"
                changed = True
            if changed:
                updated += 1

    removed = 0
    for rel, row in existing_map.items():
        if rel not in found_paths and rel not in migrated_old_rels:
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
    page: int = 1,
    page_size: int = 50,
) -> dict[str, Any]:
    stmt = select(StrmScrapeItem)
    if status and status in ("pending", "scraped", "failed", "doubt"):
        stmt = stmt.where(StrmScrapeItem.status == status)
    if media_type and media_type in ("movie", "tv"):
        stmt = stmt.where(StrmScrapeItem.media_type == media_type)
    if dir_prefix and dir_prefix.strip():
        pref = dir_prefix.strip().strip("/")
        stmt = stmt.where(or_(StrmScrapeItem.dir_rel == pref, StrmScrapeItem.dir_rel.like(f"{pref}/%")))
    if q and q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                StrmScrapeItem.title.ilike(like),
                StrmScrapeItem.file_name.ilike(like),
                StrmScrapeItem.rel_path.ilike(like),
            )
        )
    if only_missing_nfo:
        stmt = stmt.where(StrmScrapeItem.has_nfo.is_(False))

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

    # 汇总统计
    all_rows = db.execute(select(StrmScrapeItem.status, StrmScrapeItem.has_nfo, StrmScrapeItem.locked)).all()
    summary = {
        "total": len(all_rows),
        "scraped": sum(1 for s, _, _ in all_rows if s == "scraped"),
        "pending": sum(1 for s, _, _ in all_rows if s == "pending"),
        "failed": sum(1 for s, _, _ in all_rows if s == "failed"),
        "doubt": sum(1 for s, _, _ in all_rows if s == "doubt"),
        "missing_nfo": sum(1 for _, has_nfo, _ in all_rows if not has_nfo),
        "locked": sum(1 for _, _, locked in all_rows if locked),
    }
    return {"total": total, "page": p, "page_size": ps, "summary": summary, "items": rows}


def list_dirs(db: Session) -> list[dict[str, Any]]:
    rows = db.execute(select(StrmScrapeItem.dir_rel, StrmScrapeItem.has_nfo, StrmScrapeItem.status)).all()
    buckets: dict[str, dict[str, Any]] = {}
    for dir_rel, has_nfo, status in rows:
        top = (str(dir_rel or "").strip("/").split("/")[0]) if dir_rel else ""
        key = top or "(根目录)"
        entry = buckets.setdefault(key, {"dir": top, "label": key, "total": 0, "missing_nfo": 0, "failed": 0})
        entry["total"] += 1
        if not has_nfo:
            entry["missing_nfo"] += 1
        if status == "failed":
            entry["failed"] += 1
    return sorted(buckets.values(), key=lambda x: x["dir"])


def _scrape_single(
    db: Session,
    item: StrmScrapeItem,
    root: Path,
    *,
    mode: str = "missing_only",
    download_images: bool = True,
    download_episode_thumbs: bool = False,
) -> str:
    """刮削单条 StrmScrapeItem，返回 scraped / skipped / failed。"""
    if mode == "missing_only" and item.has_nfo and item.status == "scraped":
        return "skipped"

    media_type = item.media_type if item.media_type in ("movie", "tv") else None
    tmdb_id = item.tmdb_id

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

    try:
        configured, details, _uw, _ew, _cache = get_tmdb_detail_cached(
            db, media_type=media_type, tmdb_id=int(tmdb_id)  # type: ignore[arg-type]
        )
    except Exception as exc:
        item.status = "failed"
        item.error = f"获取 TMDB 详情失败：{exc}"
        return "failed"

    if not configured or not isinstance(details, dict):
        item.status = "failed"
        item.error = "TMDB 未配置或无对应详情数据"
        return "failed"

    # 更新索引元数据
    if not item.locked:
        title = str(details.get("title") or details.get("name") or item.title or "").strip()
        if title:
            item.title = title[:500]
        dstr = str(details.get("release_date") or details.get("first_air_date") or "")
        if len(dstr) >= 4 and dstr[:4].isdigit():
            item.year = int(dstr[:4])
    item.poster_path = str(details.get("poster_path") or "")[:500] or item.poster_path

    # 落盘 NFO & 图片
    full_strm = (root / item.rel_path).resolve()
    root_resolved = root.resolve()
    if root_resolved not in full_strm.parents:
        item.status = "failed"
        item.error = "路径越界，已拒绝写入"
        return "failed"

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
    overwrite = mode == "overwrite"

    try:
        if media_type == "movie":
            nfo_path = parent_dir / "movie.nfo"
            if overwrite or not nfo_path.exists():
                nfo_path.parent.mkdir(parents=True, exist_ok=True)
                nfo_path.write_bytes(nfo_service.render_movie_nfo(proxy_item, details))
            if download_images:
                nfo_service.download_artwork_for_dir(parent_dir, details, overwrite=overwrite)
        else:
            # tvshow.nfo 放在剧集根（如果当前目录叫 Season XX 则放上一级）
            show_dir = parent_dir.parent if parent_dir.name.lower().startswith("season") and parent_dir.parent != root_resolved else parent_dir
            tvshow_nfo = show_dir / "tvshow.nfo"
            if overwrite or not tvshow_nfo.exists():
                tvshow_nfo.parent.mkdir(parents=True, exist_ok=True)
                tvshow_nfo.write_bytes(nfo_service.render_tvshow_nfo(proxy_item, details))
            ep_nfo = parent_dir / f"{stem}.nfo"
            if overwrite or not ep_nfo.exists():
                ep_nfo.parent.mkdir(parents=True, exist_ok=True)
                ep_nfo.write_bytes(nfo_service.render_episode_nfo(proxy_item, details))
            if download_images:
                nfo_service.download_artwork_for_dir(show_dir, details, overwrite=overwrite)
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
    except OSError as exc:
        item.status = "failed"
        item.error = f"写入本地 NFO 失败：{exc}"
        return "failed"

    has_nfo, has_poster = _check_nfo_and_poster(root, item.rel_path, media_type)
    item.has_nfo = has_nfo
    item.has_poster = has_poster
    item.status = "scraped"
    item.error = None
    item.scraped_at = _now()
    item.metadata_json = json.dumps(
        {
            "overview": str(details.get("overview") or "")[:500],
            "vote_average": details.get("vote_average"),
            "genres": [g.get("name") for g in (details.get("genres") or []) if isinstance(g, dict)][:6],
        },
        ensure_ascii=False,
    )
    return "scraped"


def scrape_one(
    db: Session,
    item_id: int,
    *,
    mode: str = "overwrite",
    download_images: bool = True,
    download_episode_thumbs: bool = False,
    strm_root: str | None = None,
) -> tuple[StrmScrapeItem | None, str]:
    item = db.get(StrmScrapeItem, int(item_id))
    if item is None:
        return None, "not_found"
    root = resolve_strm_root(db, strm_root)
    outcome = _scrape_single(
        db,
        item,
        root,
        mode=mode,
        download_images=download_images,
        download_episode_thumbs=download_episode_thumbs,
    )
    db.flush()
    return item, outcome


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
) -> tuple[StrmScrapeItem | None, str]:
    item = db.get(StrmScrapeItem, int(item_id))
    if item is None:
        return None, "not_found"
    item.media_type = media_type
    item.tmdb_id = int(tmdb_id)
    if title is not None and title.strip():
        item.title = title.strip()[:500]
    if year is not None:
        item.year = int(year)
    if season is not None:
        item.season = int(season)
    if episode is not None:
        item.episode = int(episode)
    item.locked = bool(lock)
    outcome = "updated"
    if rescrape:
        root = resolve_strm_root(db, strm_root)
        outcome = _scrape_single(db, item, root, mode="overwrite", download_images=download_images)
    db.flush()
    return item, outcome


def scrape_items(
    db: Session,
    *,
    item_ids: Sequence[int] | None = None,
    dir_prefix: str | None = None,
    mode: str = "missing_only",
    download_images: bool = True,
    download_episode_thumbs: bool = False,
    strm_root: str | None = None,
) -> dict[str, Any]:
    """同步批量刮削（支持限定目录 / 指定 ID / 仅补缺失或全量覆盖 / 协同停止）。"""
    root = resolve_strm_root(db, strm_root)
    stmt = select(StrmScrapeItem)
    if item_ids:
        stmt = stmt.where(StrmScrapeItem.id.in_([int(i) for i in item_ids]))
    if dir_prefix and dir_prefix.strip():
        pref = dir_prefix.strip().strip("/")
        stmt = stmt.where(or_(StrmScrapeItem.dir_rel == pref, StrmScrapeItem.dir_rel.like(f"{pref}/%")))
    rows = list(db.scalars(stmt.order_by(StrmScrapeItem.id.asc())).all())

    with _STATE_LOCK:
        if _PROGRESS["running"]:
            return {
                "ok": False,
                "already_running": True,
                "stopped": False,
                "total": int(_PROGRESS.get("total") or 0),
                "scraped": int(_PROGRESS.get("scraped") or 0),
                "skipped": int(_PROGRESS.get("skipped") or 0),
                "failed": int(_PROGRESS.get("failed") or 0),
                "message": "已有刮削任务正在运行中，请稍候或先停止当前任务",
            }
        _STOP_EVENT.clear()
        _PROGRESS.update(
            {
                "running": True,
                "total": len(rows),
                "processed": 0,
                "scraped": 0,
                "skipped": 0,
                "failed": 0,
                "current": "",
                "started_at": _now().isoformat(),
                "finished_at": None,
                "message": "正在刮削",
            }
        )

    from app.services import task_heartbeat

    scraped = skipped = failed = 0
    stopped = False
    try:
        with task_heartbeat.start_task(
            "strm_scrape:batch",
            kind="strm_scrape",
            module="strm_scrape",
            action=f"scrape:{mode}",
            name=f"STRM 批量刮削（{dir_prefix or '全部'}）",
            stage="scraping",
            progress=f"准备刮削 {len(rows)} 项",
            timeout_seconds=900.0,
        ) as hb:
            for idx, row in enumerate(rows, start=1):
                if _STOP_EVENT.is_set():
                    stopped = True
                    break
                with _STATE_LOCK:
                    _PROGRESS["current"] = row.rel_path
                hb.beat(
                    stage="scraping",
                    progress=f"正在刮削 {idx}/{len(rows)}：{row.file_name or row.rel_path}",
                    done=idx - 1,
                    total=len(rows),
                )
                res = _scrape_single(
                    db,
                    row,
                    root,
                    mode=mode,
                    download_images=download_images,
                    download_episode_thumbs=download_episode_thumbs,
                )
                if res == "scraped":
                    scraped += 1
                elif res == "skipped":
                    skipped += 1
                else:
                    failed += 1
                with _STATE_LOCK:
                    _PROGRESS["processed"] += 1
                    _PROGRESS["scraped"] = scraped
                    _PROGRESS["skipped"] = skipped
                    _PROGRESS["failed"] = failed
                # v2.41.4: 逐条短事务提交，避免刮削循环中持续持有 SQLite 写锁做 TMDB/海报 HTTP 引发全站 DB_BUSY
                try:
                    db.commit()
                except Exception as commit_exc:
                    logger.warning("strm_scrape 单条提交失败，已回滚继续 rel=%s err=%s", row.rel_path, commit_exc)
                    db.rollback()
            hb.beat(
                stage="done",
                progress=f"刮削完成（成功 {scraped} / 跳过 {skipped} / 失败 {failed}）",
                done=len(rows),
                total=len(rows),
            )
    finally:
        with _STATE_LOCK:
            _PROGRESS["running"] = False
            _PROGRESS["current"] = ""
            _PROGRESS["finished_at"] = _now().isoformat()
            _PROGRESS["message"] = (
                f"已停止（已刮削 {scraped} / 跳过 {skipped} / 失败 {failed}）"
                if stopped
                else f"刮削完成（成功 {scraped} / 跳过 {skipped} / 失败 {failed}）"
            )

    res_out = {
        "ok": failed == 0,
        "stopped": stopped,
        "total": len(rows),
        "scraped": scraped,
        "skipped": skipped,
        "failed": failed,
        "message": get_progress()["message"],
    }
    try:
        from app.services import operation_logs

        operation_logs.write_operation_log(
            db,
            module="strm_scrape",
            action=f"scrape:{mode}",
            status="stopped" if stopped else ("success" if failed == 0 else "failed"),
            trigger="scrape",
            target_type="strm_scrape",
            summary=res_out["message"],
            detail=res_out,
        )
    except Exception as _exc:
        logger.warning("handled exception at services/strm_scrape/scraper.py:743: %s", _exc)
    return res_out


def scan_orphans(db: Session, *, strm_root: str | None = None) -> list[dict[str, Any]]:
    """扫描 StrmRootDir 下的孤立元数据文件（没有对应 .strm 的 .nfo / poster.jpg / fanart.jpg / -thumb.jpg）。"""
    root = resolve_strm_root(db, strm_root)
    if not root.is_dir():
        return []

    # 统计每个目录下（含子目录）是否存在任意 .strm，以及本目录内每个 .strm 的 stem
    dirs_with_strm_in_subtree: set[Path] = set()
    stems_by_dir: dict[Path, set[str]] = {}
    for current, _, filenames in os.walk(root):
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
    for current, _, filenames in os.walk(root):
        cur_path = Path(current)
        dir_stems = stems_by_dir.get(cur_path, set())
        has_any_strm = cur_path in dirs_with_strm_in_subtree
        for name in sorted(filenames):
            low = name.lower()
            full = cur_path / name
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
                        "rel_path": full.relative_to(root).as_posix(),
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
    """安全删除孤立元数据文件（严格限制在 StrmRootDir 内部、禁止符号链接、仅允许元数据后缀）。"""
    root = resolve_strm_root(db, strm_root).resolve()
    candidates = list(rel_paths) if rel_paths else [row["rel_path"] for row in scan_orphans(db, strm_root=str(root))]
    deleted = 0
    failed: list[str] = []
    for rel in candidates:
        cleaned = str(rel or "").strip().replace("\\", "/").lstrip("/")
        if not cleaned or ".." in cleaned.split("/"):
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
