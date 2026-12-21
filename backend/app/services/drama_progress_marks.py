"""Task-scoped progress evidence. Readers never initialize, repair or flush marks."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import posixpath

from sqlalchemy import select

from app.models.drama_progress_mark import DramaProgressMark as Mark
from app.models.drama_slot_cutover import DramaSlotCutoverControl as Control
from app.services.drama_migration_contracts import AnchorDecision, EpisodePair, ReplicaEvidence
from app.services.drama_start_anchor import anchor_hash, binding_version, positive, task_extra, value


def scope_hash(task) -> str:
    path = str(value(task, "savepath") or "").strip().replace("\\", "/")
    parts = (value(task, "account_name"), task_extra(task).get("cross_drive_account_id"),
             posixpath.normpath("/" + path.lstrip("/")), value(task, "tmdb_media_type") or "tv",
             value(task, "tmdb_id"), value(task, "episode_order_mode") or "aired",
             value(task, "tmdb_episode_group_id"))
    return sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def read_progress_marks(db, task_ids) -> dict[int, Mark]:
    with db.no_autoflush:
        return {m.task_id: m for m in db.scalars(select(Mark).where(Mark.task_id.in_(task_ids))
                                                .execution_options(populate_existing=True))}


def runtime_anchor(data):
    """A one-shot schedule bypass must still honor a previously bound logical range."""
    from sqlalchemy.orm import raiseload
    from app.db.session import SessionLocal
    from app.models.task import Task

    tid = data.get("task_id")
    if not tid or not data.get("task_uid"):
        return None
    with SessionLocal() as db:
        mark = read_progress_marks(db, [tid]).get(tid)
        if mark is None or mark.anchor_state == "none":
            return None
        task = db.scalar(select(Task).where(Task.id == tid, Task.task_uid == data["task_uid"])
                         .options(raiseload(Task.executions)))
        if task is None or task.tmdb_id != data.get("tmdb_id"):
            return AnchorDecision("invalidated", reason="ANCHOR_INVALIDATED")
        return mark_view(task, mark).anchor


def read_controls(db, task_ids, *, for_write=False):
    stmt = select(Control).where(Control.task_id.in_(task_ids)).execution_options(populate_existing=True)
    if for_write:
        stmt = stmt.with_for_update()
    with db.no_autoflush:
        return {c.task_id: c for c in db.scalars(stmt)}


def protected_route(task, control) -> bool:
    return control is not None and (
        control.task_uid != task.task_uid or control.read_route != "v2" or bool(control.active_op_id)
        or control.phase not in {"active", "idle"}
    )


@dataclass(frozen=True)
class MarkView:
    anchor: AnchorDecision
    snapshot_epoch: int = 0
    retire_epoch: int = 0
    history: frozenset[EpisodePair] = frozenset()
    retired: frozenset[ReplicaEvidence] = frozenset()
    watermark: EpisodePair | None = None
    state: str = ""


def _pair(raw):
    if not isinstance(raw, (list, tuple)) or len(raw) != 2 or not all(map(positive, raw)):
        raise ValueError("invalid progress pair")
    return int(raw[0]), int(raw[1])


def mark_view(task, mark) -> MarkView:
    fid = str(value(task, "startfid") or "").strip()
    anchor = AnchorDecision("unresolved", reason="ANCHOR_UNRESOLVED") if fid else AnchorDecision("none")
    if mark is None:
        return MarkView(anchor)
    if mark.task_uid != value(task, "task_uid") or mark.scope_hash != scope_hash(task):
        return MarkView(AnchorDecision("invalidated", reason="ANCHOR_INVALIDATED"), state="conflict")
    try:
        if mark.anchor_state != "none":
            pair = _pair((mark.anchor_season, mark.anchor_episode)) if mark.anchor_season else None
            if (mark.anchor_state == "verified" and pair and fid and mark.binding_version == binding_version(task)
                    and mark.anchor_fid_hash == anchor_hash(value(task, "shareurl"), fid)):
                anchor = AnchorDecision("verified", mark.anchor_fid_hash, pair, mark.binding_version)
            elif mark.anchor_state in {"ambiguous", "unresolved"}:
                anchor = AnchorDecision(mark.anchor_state, pair=pair, reason="ANCHOR_" + mark.anchor_state.upper())
            else:
                anchor = AnchorDecision("invalidated", pair=pair, reason="ANCHOR_INVALIDATED")
        good = json.loads(mark.last_good_json)
        retired = json.loads(mark.retired_pairs_json)
        history = frozenset(_pair(p) for p in good.get("pairs", ()))
        watermark = _pair(good["watermark"]) if good.get("watermark") else max(history, default=None)
        replicas = frozenset(ReplicaEvidence(_pair(r["pair"]), r["replica_hash"]) for r in retired)
        if any(not r.replica_hash or not isinstance(r.replica_hash, str) for r in replicas):
            raise ValueError("invalid retired replica")
        return MarkView(anchor, mark.snapshot_epoch, mark.retire_epoch, history, replicas, watermark, mark.evidence_state)
    except (AttributeError, ValueError, KeyError, TypeError):
        return MarkView(anchor, state="conflict")


def record_retirement(db, tid, replicas, empty):
    from sqlalchemy import inspect
    from app.models.task import Task

    # Partial legacy stores can predate the progress ledger. Never initialize schema here.
    if inspect(db.connection()).has_table(Mark.__tablename__):
        task = db.get(Task, tid)
        record_progress_mark(db, task, retired=replicas, last_replica=empty)


def restore_snapshot_replicas(db, task, snapshot, started):
    """Only a fresh, fully scoped scan can supersede physical retirement evidence."""
    from app.services.drama_progress_evidence import snapshot_replicas

    mark = db.get(Mark, task.id, with_for_update=True, populate_existing=True)
    if not mark or not mark.retire_epoch:
        return
    if mark.updated_at and mark.updated_at.replace(tzinfo=None) > started:
        raise RuntimeError("扫描期间进度已变化，请重新核验")
    replicas = {r for r in snapshot_replicas(snapshot, None) if not r.replica_hash.startswith("snapshot:")}
    if replicas:
        record_progress_mark(db, task, snapshot=replicas)


def record_progress_mark(db, task, *, snapshot=None, retired=(), last_replica=False, anchor=None):
    """Explicit writer for the owning snapshot, retirement or binding transaction.

    Serialize on the task even before the first mark exists. No commit here.
    snapshot must be the verified replica set from a successful, complete scan.
    """
    from app.models.task import Task

    retired = frozenset(retired)
    if snapshot is None and not retired and anchor is None:
        raise ValueError("progress event required")
    if last_replica and not retired:
        raise ValueError("last replica requires retirement evidence")
    uid = db.scalar(select(Task.task_uid).where(Task.id == task.id).with_for_update())
    if not uid or task.task_uid != uid:
        raise ValueError("stale task")
    mark = db.scalar(select(Mark).where(Mark.task_id == task.id).with_for_update()
                     .execution_options(populate_existing=True))
    if mark is None:
        mark = Mark(task_id=task.id, task_uid=uid, scope_hash=scope_hash(task), binding_version=binding_version(task),
                    anchor_state="none", snapshot_epoch=0, retire_epoch=0, evidence_state="partial",
                    last_good_json="{}", retired_pairs_json="[]")
        db.add(mark)
    previous = mark_view(task, mark)
    if previous.state == "conflict":
        raise ValueError("progress scope or evidence conflict")
    epoch = max(mark.snapshot_epoch, mark.retire_epoch) + 1
    if anchor is not None:
        mark.anchor_state = anchor.state
        mark.anchor_season, mark.anchor_episode = anchor.pair or (None, None)
        mark.anchor_fid_hash = anchor.anchor_fid_hash
        mark.binding_version = binding_version(task)
    tombstones = previous.retired | retired
    if retired:
        mark.retire_epoch = epoch
        if last_replica:
            mark.evidence_state = "retired_empty"
    if snapshot is not None:
        snapshot = frozenset(snapshot)
        mark.snapshot_epoch = epoch
        tombstones -= snapshot
        if snapshot:
            pairs = sorted({r.pair for r in snapshot})
            mark.last_good_json = json.dumps(dict(pairs=pairs, watermark=pairs[-1]))
            mark.evidence_state = "partial"
    mark.retired_pairs_json = json.dumps([dict(pair=r.pair, replica_hash=r.replica_hash)
                                         for r in sorted(tombstones, key=lambda r: (r.pair, r.replica_hash))])
    mark.updated_at = datetime.now(timezone.utc)
    db.flush([mark])
    return mark
