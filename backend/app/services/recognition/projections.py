"""Offline views. A projected display value is never a coverage or a write grant."""
from __future__ import annotations

from typing import Literal

from app.services.canonical_episode_slot import CanonicalEpisodeSlot, episode_numbers

from .contracts import RecognitionResult

Consumer = Literal["snapshot", "dedup", "preview", "index"]


def main_coverage(result: RecognitionResult) -> tuple[tuple[int, int], ...]:
    slot = result.slot_identity
    if (result.needs_confirm or result.content_role != "main" or slot.part or
            slot.season is None or slot.season <= 0 or slot.evidence_level not in ("explicit", "mapped")):
        return ()
    return tuple((slot.season, ep) for ep in episode_numbers(slot))


def canonical_slot(result: RecognitionResult) -> CanonicalEpisodeSlot | None:
    """Use the frozen slot hash contract, never the persistence/ORM factory."""
    s = result.slot_identity
    if not result.work_key or s.season is None:
        return None
    if s.period_no is not None:
        kind, first, last = "period", str(s.period_no), str(s.period_no)
    elif s.episode is not None:
        kind, first, last = "ep", s.episode, s.episode_end or s.episode
    elif s.variety_date:
        kind, first, last = "period", f"{s.variety_date:04d}", f"{s.variety_date:04d}"
    else:
        return None
    return CanonicalEpisodeSlot(result.work_key, s.media_type, s.season, kind, first, last,
                                s.part, s.edition.casefold(), result.content_variant.casefold(), s.hdr_bucket)


def project(result: RecognitionResult, consumer: Consumer) -> dict:
    """Fresh consumer objects share only immutable real identity."""
    data = dict(slot_identity=result.slot_identity, content_role=result.content_role,
                write_permission_grant=result.write_permission_grant)
    if consumer == "preview":
        return dict(data, display_number=result.display_number, needs_confirm=result.needs_confirm)
    if consumer == "snapshot":
        return dict(data, physical_files=1, coverage=main_coverage(result))
    slot = canonical_slot(result)
    if consumer == "dedup":
        return dict(data, dedup_key=slot)
    if consumer == "index":
        return dict(data, slot_hash=slot.slot_hash if slot else None, coverage=main_coverage(result))
    raise ValueError("Unknown recognition projection")
