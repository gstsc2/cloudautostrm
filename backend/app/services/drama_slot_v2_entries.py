"""Local-only evidence used identically by live writes and legacy reconciliation."""
from __future__ import annotations

from datetime import date, datetime, timezone
import logging
import re
import zlib

from sqlalchemy import select

from app.models.task import Task
from app.services.canonical_episode_slot import CanonicalEpisodeSlot, anchored, replica_hash

logger = logging.getLogger(__name__)


def task_identity(db, tid):
    return db.execute(select(Task.id, Task.task_uid, Task.tmdb_media_type, Task.tmdb_id,
                             Task.episode_order_mode, Task.tmdb_episode_group_id)
                      .where(Task.id == tid)).first()


def _mapper(db, task):
    from app.services.drama_update_progress import EpisodeSlotMapper, _saved_slot_mapper
    from app.services.monitor_organize import episode_groups as groups

    gid = task.tmdb_episode_group_id
    if not gid:
        return _saved_slot_mapper(db, task) if task.episode_order_mode == "aired" else EpisodeSlotMapper(None)
    cache = groups.GroupCache
    raw = db.scalar(select(cache.payload_json).where(
        cache.tmdb_id.in_([task.tmdb_id, 0]), cache.group_id == gid,
    ).order_by(cache.fetched_at.desc()).limit(1))
    if raw:
        try:
            payload = groups._normalize(groups._decode(raw), task.tmdb_id, gid)
            return EpisodeSlotMapper({"seasons_full": groups.convert_episode_group_payload_to_seasons(payload)})
        except (TypeError, ValueError, KeyError, zlib.error) as exc:
            logger.warning("Invalid cached order for task %s (%s)", task.id, type(exc).__name__)
    return EpisodeSlotMapper(None)


class SlotBuilder:
    def __init__(self, db, task):
        self.db, self.task, self.mapper = db, task, None
        self.group_numbers = set()

    def ordinal(self, season, episode, period):
        if not period and episode <= 9999:
            if not 101 <= episode <= 1231:
                return episode or None
            try:
                date(2000, *divmod(episode, 100))  # MMDD can include leap day.
            except ValueError:
                return episode
        if self.mapper is None:
            self.mapper = _mapper(self.db, self.task)
            if self.task.tmdb_episode_group_id:
                self.group_numbers = {(sn, e.get("episode_number")) for sn, entries in self.mapper.episodes.items()
                                      for e in entries if isinstance(e, dict)}
        if not period:
            # No cached season count cannot prove a four-digit MMDD is an episode.
            if episode <= 1231 and self.mapper.counts.get(season, 0) < episode:
                return self.mapper.episode(season, None, f"{episode:04d}")
            if 10000000 <= episode <= 99999999:
                return self.mapper.episode(season, None, str(episode))
            return self.mapper.episode(season, episode) if episode <= 123189 else None
        token = re.sub(r"[-./]", "", period)
        if len(token) == 6 and token.isdigit() and 1 <= int(token[4:]) <= 89:
            token = token[:4]
        if token.isdigit() and len(token) in (4, 8):
            return self.mapper.episode(season, None, token)
        if self.task.tmdb_episode_group_id:
            match = re.fullmatch(r"(?:第\s*)?(\d{1,4})(?:\s*期)?", period)
            if match and (season, int(match[1])) in self.group_numbers:
                return int(match[1])
        return None

    def build(self, raw, account_id, *, legacy_id=None):
        season = int(raw["season"]) if raw.get("season") is not None else 1
        number = int(raw.get("episode") or 0)
        period = str(raw.get("period_raw") or raw.get("period") or "") or None
        if season < 0 or (number <= 0 and not period):
            raise ValueError("Invalid season or ordinal")
        ep = self.ordinal(season, number, period)
        if not period and ep != number:
            period = f"{number:04d}"
        end = int(raw.get("episode_end") or ep or 0) if not period else ep
        path = str(raw.get("full_path") or "").strip()
        fid = str(raw.get("fid") or "").strip() or None
        valid = anchored(account_id, fid)
        state = "verified" if valid else "unanchored"
        if not ep or not 0 <= end - ep <= 200 or len(path) > 750:
            state = "ambiguous" if valid else "unanchored"
        slot = CanonicalEpisodeSlot.from_entry(self.task, dict(raw, period_raw=period, season=season,
                                                             episode=ep, episode_end=end))
        return dict(task_id=self.task.id, slot_schema_version=1,
                    slot_hash=slot.slot_hash, replica_hash=replica_hash(account_id, fid, path, legacy_id),
                    season=season, episode=ep, episode_end=end,
                    quality_rank=int(raw["quality_rank"]) if raw.get("quality_rank") is not None else 1,
                    account_id=account_id, fid=fid if fid and len(fid) <= 128 else None,
                    file_size=int(raw["file_size"]) if raw.get("file_size") not in (None, "") else None,
                    full_path=path if path and len(path) <= 750 else None, verification_state=state,
                    **slot.storage_fields("backfill" if legacy_id else raw.get("source_kind")),
                    updated_at=datetime.now(timezone.utc))
