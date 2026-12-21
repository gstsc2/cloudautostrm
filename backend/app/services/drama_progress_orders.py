"""Resolve a page of task orders from local evidence without refreshing TMDB."""
from sqlalchemy import select

from app.models.tmdb_episode_group_cache import TmdbEpisodeGroupCache as GroupCache
from app.services.monitor_organize import episode_groups


def cached_group_source(db, pending, language):
    """Page-local source. A miss must never initiate a fetch or a cache write."""
    tids = {tid for tid, _, _ in pending}
    gids = {gid for _, _, gid in pending if gid}
    rows = db.execute(select(GroupCache.tmdb_id, GroupCache.group_id, GroupCache.payload_json).where(
        GroupCache.language == language,
        GroupCache.tmdb_id.in_(tids) | ((GroupCache.tmdb_id == 0) & GroupCache.group_id.in_(gids)),
    ).order_by(GroupCache.fetched_at))
    return episode_groups.GroupSource(None, str(id(db.get_bind())), "", language, False,
                       {(tid, gid): raw for tid, gid, raw in rows})


def progress_orders(db, tasks, *, cache_language=None):
    from app.services.monitor_organize.identify_words import get_global_identify_words

    words = get_global_identify_words(db)
    pending = {}
    for task in tasks:
        tid = getattr(task, "tmdb_id", None)
        if not tid or getattr(task, "tmdb_media_type", "") == "movie":
            continue
        mode, gid, _ = episode_groups.choose_episode_order(
            task=task, tmdb_id=tid, path=f"{getattr(task, 'savepath', '')}/{getattr(task, 'taskname', '')}", words=words)
        if mode != "aired":
            pending.setdefault((int(tid), mode, gid), []).append(int(task.id))
    if not pending:
        return {}
    if cache_language:
        src = cached_group_source(db, pending, cache_language)
    else:
        episode_groups.finish_read(db)
        src = episode_groups.group_source(db)
    orders = {}
    for (tid, mode, gid), ids in pending.items():
        order = episode_groups.resolve_episode_order(tmdb_id=tid, mode=mode, group_id=gid, source=src)
        orders.update(dict.fromkeys(ids, order))
    return orders
