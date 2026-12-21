"""Short database phases for manual STRM scraping and rematching."""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.strm_scrape import StrmScrapeItem
from app.services.media_lineage.store import savepoint

logger = logging.getLogger(__name__)


def _version(row):
    return tuple(getattr(row, col.key) for col in StrmScrapeItem.__table__.columns)


def scrape_detached(db, ids, root, *, mode, download_images, download_episode_thumbs=False,
                    expected_identity=None, refresh_trigger=None):
    """Run only on detached objects. Revalidate the full input before publishing a result."""
    from app.services.strm_scrape import scraper
    from app.services.strm_scrape.batch_engine import derive_show_dir_rel

    bind = db.get_bind()
    with Session(bind) as reader:
        snapshots = {r.id: r for r in reader.scalars(select(StrmScrapeItem).where(StrmScrapeItem.id.in_(ids)))}
    versions = {key: _version(row) for key, row in snapshots.items()}

    def still_current(key):
        with Session(bind) as reader:
            live = reader.get(StrmScrapeItem, key)
            return live is not None and _version(live) == versions[key]

    show_dirs, artwork_dirs, refresh_dirs = set(), set(), set()
    results = {}
    try:
        for item_id in ids:
            row = snapshots.get(item_id)
            if row is None or (expected_identity and (row.media_type, row.tmdb_id) != expected_identity):
                continue
            if not row.title and ids[0] in snapshots:
                row.title = snapshots[ids[0]].title
            with Session(bind, info={"short_worker_reads": True}) as worker:
                results[item_id] = scraper._scrape_single(
                    worker, row, root, mode=mode, download_images=download_images,
                    download_episode_thumbs=download_episode_thumbs,
                    tvshow_written_dirs=show_dirs, artwork_done_dirs=artwork_dirs, still_current=still_current,
                )
    finally:
        scraper.nfo_service.close_all_image_sessions()

    # Reserve SQLite's writer before re-reading. MySQL locks rows in ascending ID order.
    with Session(bind) as writer, writer.begin(), savepoint(writer):
        for key in sorted(results):
            current = writer.get(StrmScrapeItem, key, with_for_update=True)
            if current is None or _version(current) != versions[key]:
                logger.warning("刮削期间媒体已变更，跳过旧结果 id=%s", key)
                results[key] = "skipped"
                continue
            if results[key] == "skipped":
                continue
            snapshot = snapshots[key]
            for col, before in zip(StrmScrapeItem.__table__.columns, versions[key]):
                value = getattr(snapshot, col.key)
                if value != before:
                    setattr(current, col.key, value)
            if results[key] == "scraped" and current.dir_rel:
                refresh_dirs.add(derive_show_dir_rel(current.dir_rel) or current.dir_rel)
    if refresh_trigger and refresh_dirs:
        scraper._enqueue_emby_refresh_for_scraped_dirs(root, refresh_dirs, trigger=refresh_trigger)
    return results.get(ids[0], "skipped")
