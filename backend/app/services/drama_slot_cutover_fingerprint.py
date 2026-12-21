"""Deterministic local snapshots and short-lived, purpose-bound preview signatures."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
import time

from sqlalchemy import select

from app.core.settings import settings
from app.models.task import Task
from app.models.tmdb_episode_group_cache import TmdbEpisodeGroupCache as Group
from app.models.tmdb_media_cache import TMDBMediaCache as Media
from app.services.canonical_episode_slot import work_key
from app.services.drama_slot_cutover_fence import reject
from app.services.drama_slot_v2_evidence import cutover_evidence
from app.services.drama_slot_v2_store import Conflict, Legacy, Slot, State

PREVIEW_TTL = 300
logger = logging.getLogger(__name__)
MAX_ROWS = 5000
RULE_VERSION = "slot-cutover-1"
KEY = ("task_id", "slot_hash", "replica_hash")
SEMANTICS = KEY + ("slot_schema_version", "work_key", "season", "episode", "episode_end",
                   "period_raw", "content_variant", "edition", "part", "hdr_bucket",
                   "account_id", "fid", "file_size", "quality_rank", "verification_state")


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False, default=datetime.isoformat).encode("utf-8")


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def records(rows):
    return [{c.key: getattr(row, c.key) for c in row.__table__.columns} for row in rows]


def slot_key(values):
    return tuple(values[k] for k in KEY)


def semantic_map(rows):
    result = {}
    for row in rows:
        values = row if isinstance(row, dict) else vars(row)
        key = slot_key(values)
        if key in result:
            reject("SLOT_IDENTITY_CONFLICT")
        result[key] = tuple(values[k] for k in SEMANTICS)
    return result


def semantic_digest(rows):
    return digest(sorted(semantic_map(rows).values()))


def _mac(task_id, uid, binding, route_epoch, fingerprint, expiry):
    if not settings.jwt_secret_key:
        reject("PREVIEW_SIGNING_UNAVAILABLE", 503)
    key = hmac.digest(settings.jwt_secret_key.encode(), b"drama/slot-cutover/preview/v1", "sha256")
    payload = canonical([task_id, uid, binding, route_epoch, fingerprint, expiry])
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def sign_preview(task_id, uid, binding, epoch, fingerprint):
    expiry = int(time.time()) + PREVIEW_TTL
    mac = _mac(task_id, uid, binding, epoch, fingerprint, expiry)
    return f"{expiry}.{fingerprint}.{mac}", datetime.fromtimestamp(expiry, timezone.utc)


def verify_token(task_id, request):
    parts = request.preview_token.split(".", 2)
    if (len(parts) != 3 or not parts[0].isascii() or not parts[0].isdigit() or len(parts[0]) > 12
            or len(parts[1]) != 64 or not parts[2].isascii()):
        reject("PREVIEW_STALE")
    expiry, fingerprint, mac = int(parts[0]), parts[1], parts[2]
    expected = _mac(task_id, request.task_uid, request.expected_binding_version,
                    request.expected_route_epoch, fingerprint, expiry)
    if not hmac.compare_digest(mac, expected) or not 0 < expiry - time.time() <= PREVIEW_TTL:
        reject("PREVIEW_STALE")
    return fingerprint


def binding_version(task):
    try:
        extra = json.loads(task.extra_json or "{}")
        version = extra.get("auto_search", {}).get("binding_version", 0)
        if type(version) is int and 0 <= version < 2**63:
            return version
    except (TypeError, ValueError, AttributeError, RecursionError) as exc:
        logger.warning("Invalid slot binding task=%s (%s)", task.id, type(exc).__name__)
        return None
    return None


def read_task(db, tid, *, lock=False):
    stmt = select(*Task.__table__.c).where(Task.id == tid)
    task = db.execute(stmt.with_for_update() if lock else stmt).one_or_none()
    if not task or not task.task_uid:
        reject("ORPHAN_TASK_ROW")
    return task


def _mapping(db, task, lock):
    if not task.tmdb_id:
        return [], not task.tmdb_episode_group_id
    gid = task.tmdb_episode_group_id
    if gid:
        stmt = (select(Group.id, Group.group_id, Group.payload_json, Group.fetched_at)
                .where(Group.tmdb_id.in_((0, task.tmdb_id)), Group.group_id == gid)
                .order_by(Group.fetched_at.desc(), Group.id))
    else:
        stmt = (select(Media.id, Media.media_type, Media.payload_json, Media.updated_at)
                .where(Media.tmdb_id == task.tmdb_id, Media.media_type == "tv")
                .order_by(Media.updated_at.desc(), Media.id))
    rows = db.execute(stmt.with_for_update() if lock else stmt).all()
    exact = all(r[1] == (gid or "tv") for r in rows)
    return [tuple(r) for r in rows], exact and (not gid or bool(rows and rows[0].payload_json))


def task_rows(db, model, tid, *, lock=False):
    stmt = select(model).where(model.task_id == tid).order_by(model.id)
    if model is Conflict:
        stmt = stmt.where(Conflict.resolved.is_(False))
    if lock:
        stmt = stmt.with_for_update()
    stmt = stmt.limit(MAX_ROWS + 1)
    rows = db.scalars(stmt.execution_options(populate_existing=True)).all()
    if len(rows) > MAX_ROWS:
        reject("CUTOVER_BUDGET_EXCEEDED")
    return rows


@dataclass
class Snapshot:
    task: object
    binding: int | None
    legacy: list
    slots: list
    conflicts: list
    files: dict
    complete: bool
    mapping_valid: bool
    schema_valid: bool
    source_digest: str
    legacy_digest: str

    def fingerprint(self, target_digest):
        return digest([self.source_digest, target_digest])


def snapshot(db, tid, control, *, lock=False):
    """The caller owns a consistent read transaction or the control row lock."""
    task = read_task(db, tid, lock=lock)
    state = db.get(State, tid, populate_existing=True, with_for_update=lock)
    slots = task_rows(db, Slot, tid, lock=lock)
    legacy = task_rows(db, Legacy, tid, lock=lock)
    conflicts = task_rows(db, Conflict, tid, lock=lock)
    files, scans, complete = cutover_evidence(db, task, legacy + slots, lock=lock, max_files=MAX_ROWS)
    mapping, valid = _mapping(db, task, lock)
    binding = binding_version(task)
    legacy_digest = digest(records(legacy))
    source = dict(
        schema=1, rules=RULE_VERSION, task=digest(dict(task._mapping)), work=work_key(task),
        binding=binding, share=digest(task.shareurl), start=digest(task.startfid),
        route=control.read_route if control else "legacy",
        route_epoch=control.route_epoch if control else 0, data_epoch=control.data_epoch if control else 0,
        state=records([state]) if state else None, legacy=legacy_digest, slots=records(slots),
        conflicts=records(conflicts), mapping=mapping, scans=scans, complete=complete,
        files=records(sorted((f for group in files.values() for f in group), key=lambda f: f.id)),
    )
    return Snapshot(task, binding, legacy, slots, conflicts, files, complete, valid,
                    state is None or state.schema_version == 1, digest(source), legacy_digest)
