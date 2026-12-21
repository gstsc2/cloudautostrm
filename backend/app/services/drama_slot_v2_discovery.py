"""Indexed startup probe. Importing this module does not load the parser or backfill worker."""
from sqlalchemy import text


# SQLite can reuse the highest deleted rowid. Deduplicate on the covering task
# index before probing state, independent of any old task-zero high-water mark.
_PENDING = text("""
    SELECT s.task_id FROM drama_episode_slot_backfill_state s
    LEFT JOIN drama_slot_cutover_controls c ON c.task_id = s.task_id
    WHERE s.status IN ('unmigrated','backfilling') AND (c.phase IS NULL OR c.phase IN ('idle','active'))
    UNION ALL
    SELECT v.task_id FROM (SELECT DISTINCT task_id FROM drama_episode_progress_index) v
    LEFT JOIN drama_episode_slot_backfill_state s ON s.task_id = v.task_id
    LEFT JOIN drama_slot_cutover_controls c ON c.task_id = v.task_id
    WHERE (s.task_id IS NULL OR s.status = 'completed_empty')
      AND (c.phase IS NULL OR c.phase IN ('idle','active'))
    LIMIT 1
""")


def pending_task(db):
    return db.scalar(_PENDING)
