"""Whole-row v1 projection. Keep every replica in v2 before overwriting a legacy winner."""
from sqlalchemy import and_, case, cast, or_, select, tuple_
from sqlalchemy.dialects.mysql import BINARY

from app.models.drama_episode_progress_index import DramaEpisodeProgressIndex as Legacy


def project_legacy(db, slots, *, preserve=False, only=None):
    from app.services.drama_slot_v2_store import insert_for

    winners = {}
    for row in slots:
        start = row["episode"]
        end = row.get("episode_end") or start
        if not start or not 0 <= end - start <= 200:
            continue
        for episode in range(start, end + 1):
            key = (row["season"], episode, row["content_variant"])
            if only is not None and key not in only:
                continue
            prev = winners.get(key)
            if prev and (prev["quality_rank"], prev["file_size"] or 0) > (row["quality_rank"], row["file_size"] or 0):
                continue
            winners[key] = dict(episode=episode, **{k: row[k] for k in (
                "task_id", "account_id", "season", "content_variant", "quality_rank", "file_size", "fid", "updated_at")})
    rows = list(winners.values())
    if preserve and rows:
        from app.services.drama_slot_v2_conflicts import migrate_rows

        # Preserve every old winner while the whole task's peer evidence is
        # intact. Only then may the first legacy upsert replace a shared FID.
        tid = rows[0]["task_id"]
        for offset in range(0, len(rows), 100):
            batch = rows[offset:offset + 100]
            keys = [(r["season"], r["episode"], r["content_variant"]) for r in batch]
            old = db.scalars(select(Legacy).where(Legacy.task_id == tid,
                tuple_(Legacy.season, Legacy.episode, Legacy.content_variant).in_(keys))
                .execution_options(populate_existing=True)).all()
            if old:
                migrate_rows(db, tid, old)
    for offset in range(0, len(rows), 100):
        batch = rows[offset:offset + 100]
        stmt = insert_for(db, Legacy).values(batch)
        fields = ("account_id", "file_size", "fid", "updated_at", "quality_rank")
        cols = Legacy.__table__.c
        new = stmt.excluded if hasattr(stmt, "excluded") else stmt.inserted
        fid = new.fid if hasattr(stmt, "excluded") else cast(new.fid, BINARY)
        same = and_(new.account_id == cols.account_id, fid == cols.fid)
        wins = or_(new.quality_rank >= cols.quality_rank, same)
        if hasattr(stmt, "excluded"):
            stmt = stmt.on_conflict_do_update(
                index_elements=["task_id", "season", "episode", "content_variant"],
                set_={k: new[k] for k in fields}, where=wins,
            )
        else:
            # MySQL evaluates assignments left-to-right. Update the comparison column last.
            stmt = stmt.on_duplicate_key_update([(k, case((wins, stmt.inserted[k]), else_=cols[k])) for k in fields])
        db.execute(stmt)
    return len(rows)
