"""Prove a complete target from exact physical identities. No projection or mutation."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import json
import posixpath
import re
from types import SimpleNamespace
from urllib.parse import unquote

from app.services.canonical_episode_slot import anchored, episode_numbers, verified_pairs, work_key
from app.services.drama_migration_contracts import CutoverVerificationSummary
from app.services.drama_progress_index import extract_progress_entry_from_file
from app.services.drama_quality_policy import parse_media_quality
from app.services.drama_slot_cutover_fence import reject
from app.services.drama_slot_cutover_fingerprint import (
    Snapshot, digest, records, semantic_digest, semantic_map, slot_key, task_rows,
)
from app.services.drama_slot_v2_conflicts import AMBIGUOUS, ORPHAN, SHARED, STITCHED, UNANCHORED
from app.services.drama_slot_v2_entries import SlotBuilder
from app.services.drama_slot_v2_store import Conflict, Legacy, Slot, valid_slot

INCOMPLETE = "EVIDENCE_INCOMPLETE"
MISMATCH = "SLOT_IDENTITY_CONFLICT"
REGRESSION = "COVERAGE_REGRESSION"
_RANGE = re.compile(r"(?i)E(\d+)\s*[-~至–]\s*E?(\d+)(?!\d|[pi]\b)")


@dataclass
class Plan:
    summary: CutoverVerificationSummary
    missing: list[dict]
    target: list[dict]
    preview_digest: str
    existing_digest: str


def _anchored(row):
    if not anchored(row.account_id, row.fid) or row.fid != row.fid.strip():
        return False
    decoded = unquote(row.fid)
    return anchored(row.account_id, decoded) and unquote(decoded) == decoded


def _oversized(values):
    for key, value in values.items():
        if key not in Slot.__table__.c or not isinstance(value, str):
            continue
        width = 750 if key == "full_path" else Slot.__table__.c[key].type.length
        if len(value) > width:
            return True
    return False


def _from_file(builder, file, source, codes):
    parent, name = posixpath.split(file.full_path)
    if (file.name != name or not name or file.full_path != file.full_path.strip()
            or posixpath.normpath(file.full_path) != file.full_path):
        codes.add(INCOMPLETE)
        return None
    quality = parse_media_quality(name, parent_path=parent)
    if ((quality.quality_source != "unknown" and quality.rank != source.quality_rank)
            or (source.file_size is not None and file.size is not None and source.file_size != file.size)):
        codes.add(STITCHED)
    if source.file_size is not None and file.size is None:
        codes.add(INCOMPLETE)
    parsed = extract_progress_entry_from_file(filename=name, full_path=parent)
    if not parsed:
        codes.add(AMBIGUOUS)
        return None
    for span in _RANGE.finditer(name):
        start, end = map(int, span.groups())
        if (not 0 <= end - start <= 200 or parsed["episode"] != start
                or (parsed.get("episode_end") or start) != end):
            codes.add(AMBIGUOUS)
            return None
    parsed.update(fid=source.fid, full_path=file.full_path, quality_rank=source.quality_rank,
                  file_size=source.file_size)
    if _oversized(parsed):
        codes.add(MISMATCH)
        return None
    row = builder.build(parsed, source.account_id, legacy_id=source.id)
    if (row["verification_state"] != "verified" or not row["episode"]
            or not 0 <= row["episode_end"] - row["episode"] <= 200):
        codes.add(AMBIGUOUS)
        return None
    return row


def _prove_replica(builder, legacy, slots, files, codes):
    sources = legacy + slots
    first = sources[0]
    if not _anchored(first):
        codes.add(UNANCHORED)
        return None
    if len({(s.season, s.content_variant) for s in sources}) > 1 or len(slots) > 1 or len(files) > 1:
        codes.add(SHARED)
    if len({(s.quality_rank, s.file_size) for s in sources}) > 1:
        codes.add(STITCHED)
    if len(files) != 1:
        if len(legacy) > 1:
            codes.add(SHARED)
        codes.add(INCOMPLETE)
        return None
    try:
        row = _from_file(builder, files[0], first, codes)
    except (ValueError, TypeError, OverflowError, KeyError, AttributeError):
        codes.add(AMBIGUOUS)
        return None
    if not row:
        if len(legacy) > 1:
            codes.add(SHARED)
        return None
    covered = set(episode_numbers(SimpleNamespace(**row)))
    token = row["period_raw"]
    if token and token.isdigit():
        covered.add(int(token))
    for old in legacy:
        if (old.season != row["season"] or old.episode not in covered
                or old.content_variant != row["content_variant"]):
            codes.add(SHARED if len(sources) > 1 or old.content_variant != row["content_variant"] else AMBIGUOUS)
    for slot in slots:
        if (not valid_slot(builder.task, slot) or _oversized(vars(slot))
                or semantic_map([slot]) != semantic_map([row])
                or (slot.full_path is not None and slot.full_path != row["full_path"])):
            codes.add(MISMATCH)
            if slot.slot_hash != row["slot_hash"]:
                codes.add(SHARED)
    return row


def _groups(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[row.account_id, row.fid].append(row)
    return groups


def _bound(task):
    from app.services.drama_autosource_ephemeral import is_linkless_autosource
    if is_linkless_autosource(task):
        return True
    active = (task.shareurl or "").strip()
    if not active or (task.shareurl_ban or "").strip():
        return False
    if not task.shareurl_list_json:
        return True
    try:
        links = json.loads(task.shareurl_list_json)
    except (TypeError, ValueError, RecursionError):
        links = None
    return isinstance(links, list) and not any(
        isinstance(link, dict) and link.get("url") == active and link.get("status") == "invalid"
        for link in links)


def validate(db, snap: Snapshot, control) -> Plan:
    task = snap.task
    codes = set()
    if (snap.binding is None or task.task_type != "drama" or not _bound(task)
            or (control and control.task_uid != task.task_uid)):
        codes.add(ORPHAN)
    if not snap.schema_valid or len(work_key(task)) > 256 or len(task.task_uid) > 64:
        codes.add(MISMATCH)
    if not snap.mapping_valid:
        codes.add(AMBIGUOUS)
    if not snap.complete or not snap.legacy:
        codes.add(INCOMPLETE)
    if snap.conflicts:
        codes.add("UNRESOLVED_CONFLICT")
    builder = SlotBuilder(db, task)
    legacy, existing = _groups(snap.legacy), _groups(snap.slots)
    target = {}
    for key in dict.fromkeys([*legacy, *existing]):
        row = _prove_replica(builder, legacy[key], existing[key], snap.files.get(key, []), codes)
        if row:
            target[slot_key(row)] = row
    rows = list(target.values())
    actual = semantic_map(snap.slots)
    expected = semantic_map(rows)
    diff = sum(expected.get(k) != values for k, values in actual.items())
    if diff:
        codes.add(MISMATCH)
    coverage = verified_pairs([SimpleNamespace(**r) for r in rows])
    trusted = {(r.season, r.episode) for r in snap.legacy if r.season > 0 and r.content_variant == "main"}
    for r in rows:
        token = r["period_raw"]
        if token and token.isdigit() and (r["season"], r["episode"]) in coverage:
            trusted.discard((r["season"], int(token)))
    if (snap.legacy and not rows) or not trusted <= coverage:
        codes.add(REGRESSION)
    # An additional replica must have an explained ordinal, even if it lost
    # the v1 quality election. Never accept an arbitrary extra v2 episode.
    ordinals = {(r.season, r.episode, r.content_variant) for r in snap.legacy}
    for row in rows:
        options = set(episode_numbers(SimpleNamespace(**row)))
        if (row["period_raw"] or "").isdigit():
            options.add(int(row["period_raw"]))
        if not any((row["season"], n, row["content_variant"]) in ordinals for n in options):
            diff += 1
            codes.add(MISMATCH)
    unverified = sum(r.verification_state != "verified" for r in snap.slots)
    summary = CutoverVerificationSummary(
        verified=not codes, v1_rows_seen=len(snap.legacy), v2_rows_written=len(rows),
        physical_files=len({r["replica_hash"] for r in rows}), logical_slots=len({r["slot_hash"] for r in rows}),
        covered_pairs=len(coverage), unresolved_conflicts=len(snap.conflicts), unverified=unverified,
        unexplained_diff=diff, blockers=tuple(sorted(codes)), digest=semantic_digest(rows),
    )
    return Plan(summary, [r for k, r in target.items() if k not in actual], rows,
                snap.fingerprint(summary.digest), digest(records(snap.slots)))


def reconcile_published(db, snap, plan):
    tid = snap.task.id
    actual = task_rows(db, Slot, tid, lock=True)
    existing = {row.id for row in snap.slots}
    if digest(records([s for s in actual if s.id in existing])) != plan.existing_digest:
        reject(MISMATCH)
    if (semantic_map(plan.target) != semantic_map(actual) or semantic_digest(actual) != plan.summary.digest
            or not all(valid_slot(snap.task, s) for s in actual)):
        reject(MISMATCH)
    if digest(records(task_rows(db, Legacy, tid, lock=True))) != snap.legacy_digest:
        reject(REGRESSION)
    if task_rows(db, Conflict, tid, lock=True):
        reject("UNRESOLVED_CONFLICT")
