"""Collect a bounded, complete filesystem snapshot before mutating the scrape index."""
import os
from pathlib import Path

from . import budgets


def stopped(root, reason, message):
    return dict(ok=False, stopped=True, reason=reason, root=str(root), total=0, added=0,
                updated=0, removed=0, message=message)


def discover(root, existing, indexes, report_progress):
    from app.services.strm_scrape import scraper

    def fail(error):
        raise error

    found, paths = [], set()
    try:
        start = root.stat()
        for current, dirs, names in os.walk(root, onerror=fail):
            dirs[:] = sorted(d for d in dirs if d and not scraper._is_excluded_rel_segment(d))
            for name in names:
                if report_progress and scraper._STOP_EVENT.is_set():
                    return stopped(root, "cancelled", "索引扫描已安全暂停")
                if not name.lower().endswith(".strm"):
                    continue
                full = Path(current) / name
                rel = full.relative_to(root).as_posix()
                if scraper._is_excluded_rel_path(rel):
                    continue
                if len(found) >= budgets.MAX_ROWS:
                    return stopped(root, "memory_guard", "本地 STRM 文件超出全库索引预算，已保留原索引")
                paths.add(rel)
                row = existing.get(rel)
                fid = row.source_fid if row is not None else None
                if not fid:
                    fid = scraper._resolve_strm_source_fid(full, rel, *indexes)
                found.append((rel, name, os.path.dirname(rel), fid))
                if report_progress and len(found) % 2000 == 0:
                    with scraper._STATE_LOCK:
                        scraper._PROGRESS.update(current=rel, message=f"正在扫描本地 .strm 索引（已发现 {len(found)} 个）")
        if not os.path.samestat(start, root.stat()):
            return stopped(root, "mount_changed", "挂载目录已变化，已保留原索引")
    except OSError as exc:
        return stopped(root, "mount_error", f"STRM 目录读取失败，已保留原索引（{type(exc).__name__}）")
    if existing and (not paths or len(paths) * 2 <= len(existing)):
        return stopped(root, "output_cliff", "STRM 目录为空或文件数量骤降，已保留原索引")
    if report_progress and scraper._STOP_EVENT.is_set():
        return stopped(root, "cancelled", "索引扫描已安全暂停")
    return found, paths


def batch_query(db, item_ids, dir_prefix, statuses, only_missing_nfo, q):
    """Probe the filtered IDs before loading any ORM rows, including on HTTP admission."""
    from sqlalchemy import or_, select
    from app.core.path_utils import escape_like
    from app.models.strm_scrape import StrmScrapeItem as Item

    stmt = select(Item)
    if item_ids is not None:
        if not item_ids:
            return None
        budgets.check_rows(len(item_ids))
        stmt = stmt.where(Item.id.in_([int(i) for i in item_ids]))
    if statuses is not None:
        valid = {"pending", "scraped", "failed", "doubt"}
        choices = valid.intersection(str(s).strip().lower() for s in statuses)
        if not choices:
            return None
        stmt = stmt.where(Item.status.in_(choices))
    prefix = (dir_prefix or "").strip().strip("/")
    if (dir_prefix or "").strip():
        stmt = stmt.where(or_(Item.dir_rel == prefix, Item.dir_rel.like(escape_like(prefix) + "/%", escape="\\")))
    if only_missing_nfo:
        stmt = stmt.where(Item.has_nfo.is_(False))
    keyword = (q or "").strip()
    if keyword:
        pattern = "%" + escape_like(keyword) + "%"
        stmt = stmt.where(or_(*(col.ilike(pattern, escape="\\") for col in (Item.title, Item.file_name, Item.rel_path))))

    if not (item_ids or prefix or statuses or only_missing_nfo or keyword):
        if reason := budgets.library_guard(db, Item.id):
            budgets.refuse(reason + "，无法整库刮削")
    limit = budgets.MAX_ROWS
    if budgets.memory_profile._current()[1]["resolved_tier"] == "eco":
        limit = min(limit, 500)
    probe = stmt.with_only_columns(Item.id).offset(limit).limit(1)
    if db.scalar(probe) is not None:
        budgets.refuse(f"本次刮削超过 {limit:,} 条，请分页选择文件")
    return stmt.order_by(Item.id).limit(limit + 1).execution_options(yield_per=256), limit
