"""Resolve real coordinates exactly once. This module never reads display numbers."""
from __future__ import annotations

from dataclasses import dataclass

from app.services.media_parser import convert_absolute_episode
from app.services.variety_engine.calendar import Calendar, valid_date
from app.services.variety_engine.periods import Period

from .contracts import EvidenceLevel, RecognitionContext, RecognitionRequest
from .normalize import Markers, seasons


@dataclass(frozen=True, slots=True)
class Coordinate:
    season: int | None
    start: int | None
    end: int | None
    day: int | None
    source: str
    level: EvidenceLevel
    applied: bool
    codes: tuple[str, ...]
    problems: tuple[str, ...]


def _source_season(req, ctx, markers, folders, problems, codes):
    values = [sn for sn in (markers.season, req.explicit_season) if sn is not None]
    if not ctx.episode_group_id and ctx.bound_season is not None:
        values.append(ctx.bound_season)
    if values:
        if len(set(values)) > 1:
            problems.append("season_conflict")
        return values[0]
    hints = set(ctx.dir_summary)
    for folder in folders:
        hints.update(seasons(folder))
    if len(hints) == 1:
        codes.append("directory_season")
        return hints.pop()
    if len(hints) > 1:
        problems.append("ambiguous_season")
    return None


def _map_group(ctx, season, start, end):
    targets = []
    for source in range(start, (end if end is not None else start) + 1):
        hits = {(row.season, row.episode) for row in ctx.group_mappings
                if ctx.work_key and row.work_key == ctx.work_key and row.group_id == ctx.episode_group_id
                and (row.source_season, row.source_episode) == (season, source)
                and row.season >= 0 and row.episode > 0}
        if len(hits) != 1:
            return None
        targets.append(hits.pop())
    sn, ep = targets[0]
    if any(pair != (sn, ep + i) for i, pair in enumerate(targets)):
        return None
    return sn, ep, targets[-1][1] if end is not None else None


def _absolute(calendar: Calendar | None, start: int, end: int | None):
    """Only a complete, contiguous set of positive season counts can prove the offset."""
    if calendar is None:
        return None
    counts = sorted((sn, n) for sn, n in calendar.season_counts if sn > 0)
    if not counts or any(sn != i or n <= 0 for i, (sn, n) in enumerate(counts, 1)):
        return None
    seasons_data = [dict(season_number=sn, episode_count=n) for sn, n in counts]

    def target(ep):
        return (1, ep) if ep <= counts[0][1] else convert_absolute_episode(seasons_data, ep)

    first, last = target(start), target(end or start)
    if first and last and first[0] == last[0]:
        return first[0], first[1], last[1] if end is not None else None
    return None


def resolve(req: RecognitionRequest, ctx: RecognitionContext, markers: Markers, period: Period,
            folders: tuple[str, ...], profile: str, role: str, calendar: Calendar | None) -> Coordinate:
    problems = [p for p in (markers.problem, period.problem) if p]
    codes = []
    sn = _source_season(req, ctx, markers, folders, problems, codes)
    start, end, day = markers.start, markers.end, period.day
    source = "none"
    level: EvidenceLevel = "none"
    applied = req.offset_applied
    if profile == "movie":
        if sn is not None or start is not None or ctx.locked_episode is not None:
            problems.append("movie_coordinate_conflict")
        return Coordinate(None, None, None, None, "movie", "explicit", applied, (), tuple(problems))

    if period.range_hint is not None:
        return Coordinate(sn, None, None, None, "range_hint", "inferred", applied, (), ("range_hint",))

    count = ctx.season_length
    if calendar and count is None:
        count = dict(calendar.season_counts).get(sn)
    verified_long = start and ((count is not None and start <= count)
                               or (calendar and calendar.contains(sn, start)))
    encoded = markers.encoded_date
    if start is not None and (start > 9999 or not verified_long):
        if encoded:
            codes.append("date_slot_token")
            if day and day % 10000 != encoded:
                problems.append("date_conflict")
            day = day or encoded
            start = end = None
        elif start > 9999:
            if start >= 10000000 and valid_date(start):
                day = start
            else:
                problems.append("unsupported_ordinal")
            start = end = None
        elif profile == "variety" and start >= 100:
            # Could be a previously rendered slot. Never divide it to recover a period.
            codes.append("unverified_display_token")
            start = end = None
    if start is not None:
        source, level = "explicit", "explicit"
        if ctx.episode_group_id:
            mapped = _map_group(ctx, sn, start, end)
            if mapped:
                sn, start, end = mapped
                source, level = "episode_group", "mapped"
            else:
                start = end = None
                problems.append("group_unresolved")
        elif ctx.order_mode == "absolute" and markers.season is None and req.explicit_season is None:
            mapped = _absolute(calendar, start, end)
            if mapped:
                sn, start, end = mapped
                source, level = "absolute", "mapped"
                if ctx.bound_season is not None and ctx.bound_season != sn:
                    problems.append("season_conflict")
            else:
                start = end = None
                problems.append("absolute_unresolved")
        elif ctx.episode_offset and not applied:
            start += ctx.episode_offset
            if end is not None:
                end += ctx.episode_offset
            applied = True
            source, level = "offset", "mapped"
            if start <= 0:
                start = end = None
                problems.append("invalid_offset")
        if start and count is not None and source in ("explicit", "offset") and (end or start) > count:
            problems.append("outside_season")
    if ctx.episode_group_id and ctx.bound_season is not None:
        if sn is not None and sn != ctx.bound_season:
            problems.append("season_conflict")
        sn = ctx.bound_season
    if ctx.locked_season is not None:
        if sn is not None and sn != ctx.locked_season:
            problems.append("locked_season_conflict")
        sn = ctx.locked_season
    if ctx.locked_episode is not None:
        if start is not None and start != ctx.locked_episode:
            problems.append("locked_episode_conflict")
            end = None
        start = ctx.locked_episode
        source, level = "manual_lock", "explicit"
    if (sn is not None and sn < 0) or (start is not None and start <= 0):
        problems.append("invalid_coordinate")
        sn = start = end = None

    if period.number is not None:
        codes.append("explicit_period")
        if not start:
            source, level = "period", "explicit"
    if day and profile == "variety" and role == "main" and sn is not None and sn > 0 and calendar:
        # A free-standing short date is insufficient. A qualified SxxE(MMDDxx)
        # may use an exact unique match, never a nearby day or another season.
        hits = calendar.on_date(sn, day) if day >= 10000 or encoded else frozenset()
        if hits and start is not None and start not in hits:
            problems.append("date_episode_conflict")
        elif len(hits) == 1 and start is None and not problems:
            start, = hits
            source, level = "air_date", "mapped"
        elif len(hits) > 1 and start is None:
            problems.append("ambiguous_air_date")
    if day and start is None:
        if period.number is None:
            source, level = "date_candidate", "inferred"
        problems.append("unmapped_date")
    if not start and period.number is None and not day:
        problems.append("missing_ordinal")
    if profile == "variety" and ctx.variety_mode == "tmdb_season" and (
        not calendar or sn is None or not start or not calendar.contains(sn, start)
    ):
        problems.append("tmdb_unverified")
    return Coordinate(sn, start, end, day, source, level, applied, tuple(codes), tuple(problems))
