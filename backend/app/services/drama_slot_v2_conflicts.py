"""Collect evidence across chunk boundaries. Never guess an episode from another account."""
from __future__ import annotations

import json
import posixpath

from sqlalchemy import func, select

from app.services.canonical_episode_slot import anchored, episode_numbers
from app.services.drama_progress_index import extract_progress_entry_from_file
from app.services.drama_slot_v2_entries import SlotBuilder, task_identity
from app.services.drama_slot_v2_evidence import collect_evidence, incompatible_replicas
from app.services.drama_slot_v2_store import Conflict, Slot, State, write_slots

SHARED = "SHARED_FID_POLLUTION"
STITCHED = "STITCHED_QUALITY_FID_MISMATCH"
AMBIGUOUS = "AMBIGUOUS_ORDINAL_OR_S00_COLLISION"
UNANCHORED = "UNANCHORED_PATH_OR_NULL_FID"
ORPHAN = "ORPHAN_TASK_ROW"


def _convert(builder, row, files, peers, live, already_shared):
    from app.services.drama_quality_policy import parse_media_quality

    codes = set()
    if not anchored(row.account_id, row.fid):
        codes.add(UNANCHORED)
    if not builder:
        return None, codes | {ORPHAN}
    if row.season < 0 or row.episode <= 0:
        return None, codes | {AMBIGUOUS}
    raw = dict(season=row.season, episode=row.episode, content_variant=row.content_variant,
               quality_rank=row.quality_rank, file_size=row.file_size, fid=row.fid)
    covered = set()
    if len(files) == 1:
        file = files[0]
        parent = posixpath.dirname(file.full_path)
        quality = parse_media_quality(file.name, parent_path=parent)
        if ((quality.quality_source != "unknown" and quality.rank != row.quality_rank)
                or (file.size and row.file_size and file.size != row.file_size)):
            codes.add(STITCHED)
        parsed = extract_progress_entry_from_file(filename=file.name, full_path=parent)
        raw.update(full_path=file.full_path, hdr_bucket=quality.hdr_tag)
        if parsed:
            first = parsed["episode"]
            end = parsed.get("episode_end") or first
            if first and 0 <= end - first <= 200:
                covered = {(parsed["season"], n, row.content_variant) for n in range(first, end + 1)}
                if (row.season, row.episode, row.content_variant) in covered:
                    raw.update(episode=first, episode_end=end)
                elif len(peers) <= 1 or parsed["season"] != row.season:
                    codes.add(AMBIGUOUS)
            raw.update(part=parsed["part"], edition=parsed["edition"], period_raw=parsed["period_raw"])
    elif files:
        codes.add(AMBIGUOUS)
    for item in live:
        numbers = episode_numbers(item)
        if (item.content_variant, item.season) != (row.content_variant, row.season) or row.episode not in numbers:
            codes.add(SHARED)
            continue
        if item.quality_rank == row.quality_rank:
            # The live projection already owns its slot-based shared-FID entry.
            return None, codes - {SHARED}
        if item.verification_state == "verified":
            covered.update((item.season, n, item.content_variant) for n in numbers)
    if already_shared or (len(peers) > 1 and not peers <= covered):
        codes.add(SHARED)
    slot = builder.build(raw, row.account_id, legacy_id=row.id)
    if slot["verification_state"] == "ambiguous" or not slot["episode"] or len(raw.get("full_path", "")) > 750:
        codes.add(AMBIGUOUS)
    if codes and UNANCHORED not in codes:
        slot["verification_state"] = "ambiguous" if codes == {AMBIGUOUS} else "conflict"
    return slot, codes


def migrate_rows(db, tid, rows):
    task = task_identity(db, tid)
    builder = SlotBuilder(db, task) if task else None
    cache, peers, live = collect_evidence(db, tid, rows)
    # Separate write calls can already have overwritten one of the v1 peers.
    # Carry that finding forward only for the same task, account and exact FID.
    shared = set(db.execute(select(Conflict.account_id, Conflict.fid).where(
        Conflict.task_id == tid, Conflict.conflict_code == SHARED, Conflict.resolved.is_(False),
        Conflict.fid.in_({row.fid for row in rows if row.fid}))))
    ledger, slots = [], []
    for row in rows:
        key = row.account_id, row.fid
        slot, codes = _convert(builder, row, cache[key], peers[key], live[key], key in shared)
        if slot:
            slots.append(slot)
        for code in sorted(codes):
            ledger.append(dict(task_id=tid, conflict_code=code, v1_row_id=row.id,
                               account_id=row.account_id, fid=row.fid,
                               detail_json=json.dumps(dict(season=row.season, episode=row.episode,
                                                           quality_rank=row.quality_rank))))
    if ledger:
        # The task checkpoint is locked across this read and insert on both dialects.
        known = set(db.execute(select(Conflict.v1_row_id, Conflict.conflict_code, Conflict.account_id, Conflict.fid)
                    .where(Conflict.task_id == tid, Conflict.resolved.is_(False),
                           Conflict.v1_row_id.in_([r.id for r in rows]))))
        new = [r for r in ledger if (r["v1_row_id"], r["conflict_code"], r["account_id"], r["fid"]) not in known]
        if new:
            db.execute(Conflict.__table__.insert(), new)
    write_slots(db, slots, backfill=True)


def guard_shared_fids(db, tid, account_id, rows, *, pending=False):
    """One live file may cover a span. Separate, incompatible ordinals require review."""
    shared, previous = incompatible_replicas(db, tid, account_id, rows, pending)
    changed = set()
    for slot in previous:
        if slot.fid in shared and slot.verification_state == "verified":
            slot.verification_state = "conflict"
            changed.add(slot.id)
    if changed:
        db.flush()
    for r in rows:
        if r["verification_state"] == "verified" and r["fid"] in shared:
            r["verification_state"] = "conflict"
    return changed


def record_live_conflicts(db, state, changed):
    """Live rows can lack a v1 ordinal entirely. Do not invent a legacy source ID."""
    tid = state.task_id
    known = {json.loads(detail).get("slot_id") for detail in db.scalars(select(Conflict.detail_json).where(
        Conflict.task_id == tid, Conflict.v1_row_id.is_(None), Conflict.resolved.is_(False)))}
    rows = db.scalars(select(Slot).where(Slot.task_id == tid,
                      Slot.verification_state != "verified").execution_options(populate_existing=True))
    for row in rows:
        if row.id in known or (row.source_kind == "backfill" and row.id not in changed):
            continue
        code = {"unanchored": UNANCHORED, "conflict": SHARED}.get(row.verification_state, AMBIGUOUS)
        detail = dict(slot_id=row.id, season=row.season, quality_rank=row.quality_rank)
        if row.episode:
            detail["episode"] = row.episode
        db.add(Conflict(task_id=tid, account_id=row.account_id, fid=row.fid, conflict_code=code,
                        detail_json=json.dumps(detail)))
    db.flush()
    state.conflict_count = db.scalar(select(func.count()).select_from(Conflict).where(
        Conflict.task_id == tid, Conflict.resolved.is_(False)))


def conflict_page(
    db,
    task_id,
    cursor,
    limit,
    *,
    include_diagnostics: bool = False,
    drive_snapshot_state: str = "complete",
    library_snapshot_state: str = "complete",
    snapshot_incomplete_reasons: list[str] | None = None,
):
    from app.core.errors import not_found

    if task_id < 1:
        raise not_found("TASK_NOT_FOUND", "任务不存在")
    task_filter = Conflict.task_id == task_id
    status = db.scalar(select(State.status).where(State.task_id == task_id))
    count = db.scalar(select(func.count()).select_from(Conflict).where(task_filter, Conflict.resolved.is_(False)))
    rows = db.scalars(select(Conflict).where(task_filter, Conflict.id > cursor)
                      .order_by(Conflict.id).limit(limit + 1)).all()
    if not rows and not db.scalar(select(Conflict.id).where(task_filter).limit(1)) and not task_identity(db, task_id):
        raise not_found("TASK_NOT_FOUND", "任务不存在")
    items = [dict(id=r.id, conflict_code=r.conflict_code, v1_row_id=r.v1_row_id, account_id=r.account_id,
                  detail=json.loads(r.detail_json), resolved=r.resolved, created_at=r.created_at, updated_at=r.updated_at)
             for r in rows[:limit]]
    result = dict(task_id=task_id, status=status or "unmigrated", unresolved_count=count, items=items,
                  next_cursor=items[-1]["id"] if len(rows) > limit else None)
    if include_diagnostics:
        from app.services.drama_slot_v2_diagnostics import diagnose_task_slot_conflicts_readonly

        result["diagnostics"] = diagnose_task_slot_conflicts_readonly(
            db,
            task_id,
            drive_snapshot_state=drive_snapshot_state,
            library_snapshot_state=library_snapshot_state,
            snapshot_incomplete_reasons=snapshot_incomplete_reasons,
            redact_fid=True,
        )
    return result
