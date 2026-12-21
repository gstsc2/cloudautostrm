"""Display-only proposals. No writes, inverse slot math or collision increments."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from app.services.monitor_organize.episode_seq import build_episode_key, compute_variety_slot_episode

if TYPE_CHECKING:
    from app.services.recognition.contracts import RecognitionContext, RecognitionRequest, RecognitionResult


@dataclass(frozen=True, slots=True)
class DisplayNumber:
    season: int | None = None
    episode: int | None = None
    slot: str | None = None
    episode_key: str = ""
    episode_seq: int | None = None
    conflict: bool = False


def display(req: RecognitionRequest, ctx: RecognitionContext, result: RecognitionResult) -> DisplayNumber:
    if result.content_profile != "variety":
        return DisplayNumber(result.season, result.episode_start)
    prior = DisplayNumber(episode_key=req.episode_key, episode_seq=req.episode_seq)
    derivative = result.content_role != "main"
    if derivative and ctx.extra_policy == "exclude":
        return prior
    sn = 0 if derivative and ctx.extra_policy == "season00" else result.season
    if (result.period_no is None and not result.air_date and not result.episode_start
            or result.reject_reason not in (None, "unmapped_date", "ambiguous_air_date", "tmdb_unverified")
            or "invalid_sequence" in result.evidence_codes or "non_file_evidence" in result.evidence_codes):
        return prior
    mode = ctx.variety_mode
    state = dict(period_no=result.period_no, date_period=result.air_date, part=result.part,
                 version_tag=result.edition, episode=result.episode_start)
    key = req.episode_key or build_episode_key(state, mode=mode)
    if req.episode_seq is not None:
        return DisplayNumber(sn, req.episode_seq, episode_key=key, episode_seq=req.episode_seq)
    if mode == "slot":
        number = compute_variety_slot_episode(result.period_no, result.air_date, result.part, result.edition)
        return DisplayNumber(sn, number, f"{number:04d}" if number is not None else None, key)
    if mode == "tmdb_season":
        return DisplayNumber(sn, None if result.needs_confirm else result.episode_start, episode_key=key)
    if mode in ("per_period", "per_file"):
        return DisplayNumber(sn, episode_key=key)
    return prior


def _conflict(result: RecognitionResult) -> RecognitionResult:
    return replace(result, display_number=replace(result.display_number, conflict=True), confidence=0.0,
                   slot_identity=replace(result.slot_identity, needs_confirm=True),
                   reject_reason="display_conflict", evidence_codes=result.evidence_codes + ("display_conflict",))


def assign(requests: tuple[RecognitionRequest, ...], ctx: RecognitionContext,
           results: list[RecognitionResult]) -> tuple[RecognitionResult, ...]:
    """Plan one work's batch, including previously numbered entries, without mutating inputs."""
    rows = list(results)
    owners = defaultdict(list)
    shared = defaultdict(set)
    high = defaultdict(int)
    order = []
    for i, result in enumerate(rows):
        if result.content_profile != "variety":
            continue
        d = result.display_number
        if type(d.episode_seq) is int and d.episode_seq > 0:
            high[d.season] = max(high[d.season], d.episode_seq)
        if d.episode is not None:
            owners[d.season, d.episode].append(i)
            if result.period_no is not None:
                shared[d.season, result.period_no, result.content_role].add(d.episode)
        elif (ctx.variety_mode in ("per_period", "per_file") and d.episode_key and
              result.reject_reason in (None, "unmapped_date") and d.episode_seq is None and
              not (ctx.extra_policy == "exclude" and result.content_role != "main")):
            order.append(i)
    order.sort(key=lambda i: (rows[i].air_date or 0, rows[i].period_no or 0,
                              {"上": 0, "中": 1, "下": 2}.get(rows[i].part, 3),
                              rows[i].edition, requests[i].file_key, requests[i].origin_name))
    for i in order:
        r = rows[i]
        d = r.display_number
        prior = shared[d.season, r.period_no, r.content_role]
        share = ctx.variety_mode == "per_period" and r.period_no is not None
        if share and len(prior) > 1:
            rows[i] = _conflict(r)
            continue
        if share and prior:
            number, = prior
        else:
            high[d.season] += 1
            number = high[d.season]
            if share:
                prior.add(number)
        rows[i] = replace(r, display_number=replace(d, episode=number, episode_seq=number))
        owners[d.season, number].append(i)
    for indices in owners.values():
        if len(indices) <= 1:
            continue
        identities = {requests[i].file_key for i in indices}
        if "" not in identities and len(identities) == 1 and len({rows[i].slot_identity for i in indices}) == 1:
            continue
        periods = {(rows[i].period_no, rows[i].content_role) for i in indices}
        if ctx.variety_mode == "per_period" and len(periods) == 1 and rows[indices[0]].period_no is not None:
            continue
        for i in indices:
            rows[i] = _conflict(rows[i])
    if ctx.variety_mode == "per_period":
        for i, r in enumerate(rows):
            if r.period_no is not None and len(shared[r.display_season, r.period_no, r.content_role]) > 1:
                if not r.display_number.conflict:
                    rows[i] = _conflict(r)
    return tuple(rows)
