"""Short, best-effort ingest and successful organize writes. No remote I/O."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
import logging
from pathlib import PurePosixPath
import random
import time

from app.services.delete_protection import live_cache_fid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.core.net_safety import scrub_sensitive_text
from app.db.session import is_lock_error
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as Entry
from app.models.media_lineage import MediaIngestLineage as Lineage
from app.services.media_lineage import fingerprints as fp

logger = logging.getLogger(__name__)


@contextmanager
def savepoint(db: Session):
    # Reserve the writer before SELECT so WAL never needs to upgrade a stale
    # snapshot. Retry only acquisition, never replay a caller's transaction.
    conn = db.connection()
    if conn.dialect.name == "sqlite" and not conn.connection.driver_connection.in_transaction:
        deadline = time.monotonic() + 2
        delay = 0.005
        while True:
            try:
                conn.exec_driver_sql("BEGIN IMMEDIATE")
                break
            except OperationalError as exc:
                if time.monotonic() >= deadline or not (is_lock_error(exc) or "busy" in str(exc.orig).lower()):
                    raise
                time.sleep(random.uniform(delay / 2, delay))
                delay = min(0.1, delay * 2)
    with db.begin_nested():
        yield


def _write(db, operation):
    for attempt in range(2):
        try:
            with savepoint(db):
                return operation()
        except Exception as exc:
            if not attempt and isinstance(exc, IntegrityError):
                continue  # concurrent first insert, re-read under lock
            count = db.info.get("media_lineage_failures", 0) + 1
            db.info["media_lineage_failures"] = count
            logger.warning("Media lineage write failed (%s), count=%d", type(exc).__name__, count)
            return None


def lineage_key_hash(account_id: int, drive_type: str, fid: str, full_path: str = "") -> str:
    identity = live_cache_fid(fid, full_path, drive_type) if str(fid).startswith("olp:") and full_path else fid or full_path
    if not identity or account_id <= 0 or not drive_type:
        raise ValueError("missing file identity")
    return sha256(f"{account_id}\x1f{drive_type.strip().lower()}\x1f{identity}".encode()).hexdigest()


def lookup_lineage(db: Session, *, account_id, drive_type, fid, full_path="", file_size=0, content_hash=""):
    key = lineage_key_hash(account_id, drive_type, fid, full_path)
    row = db.scalar(select(Lineage).where(Lineage.lineage_key_hash == key, Lineage.status == "active")
                    .execution_options(populate_existing=True))
    if not row or not row.tmdb_id or (file_size and row.file_size and file_size != row.file_size):
        return None
    if row.content_hash:
        current = fp.resolve_hash(db, account_id=account_id, drive_type=drive_type, fid=fid,
                                  content_hash=content_hash, file_size=file_size)
        if current and row.content_hash_algo == current.algo and current.value != row.content_hash:
            return None
    return row


def _upsert(db, *, account_id, drive_type, fid, full_path, file_size, key, source_kind,
            source_ref="", source_task_id=None, origin_path=None, strm_rel_path=None, previous_fid=""):
    digest = lineage_key_hash(account_id, drive_type, fid, full_path)
    row = db.scalar(select(Lineage).where(Lineage.lineage_key_hash == digest)
                    .with_for_update().execution_options(populate_existing=True))
    incoming = bool(previous_fid and previous_fid != fid)
    if incoming:
        # Path-addressed drives change the file identity on a move. Carry the provenance forward.
        old_key = lineage_key_hash(account_id, drive_type, previous_fid)
        old = db.scalar(select(Lineage).where(Lineage.lineage_key_hash == old_key).with_for_update())
        if old is not None:
            if row is not None and row is not old:
                # 保留旧版历史和外键，先让出唯一键，再移动新版，避免丢失识别和来源。
                row.status, row.strm_rel_path = "superseded", None
                row.lineage_key_hash = sha256(f"superseded:{row.id}:{digest}".encode()).hexdigest()
                db.flush()
            row = old
            row.lineage_key_hash, row.fid = digest, fid if len(fid) <= 128 else ""
            row.strm_rel_path = None
            incoming = False
    if row is None:
        row = Lineage(lineage_key_hash=digest, account_id=account_id, drive_type=drive_type.strip().lower(),
                      fid=fid if len(fid) <= 128 else "", origin_path=origin_path or full_path, source_kind=source_kind)
        db.add(row)
    elif (incoming or (source_kind == "library_migrate" and row.status != "active")
          or (row.file_size and file_size and row.file_size != file_size)
          or (key and row.content_hash_algo == key.algo and row.content_hash != key.value)):
        # A path or provider ID was reused by a different physical file.
        row.tmdb_id = row.media_type = row.season = row.episode = row.identify_layer = None
        row.content_hash = row.content_hash_algo = row.strm_rel_path = row.target_path = None
        row.source_ref_hash = row.source_ref_display = row.source_task_id = None
        row.origin_path, row.source_kind = origin_path or full_path, source_kind
        row.status, row.revoked_at, row.revoked_reason = "active", None, None
        row.identify_confidence = 0
    if source_kind == "library_migrate":
        row.drive_type, row.source_task_id = drive_type.strip().lower(), source_task_id
        if (row.target_path or row.origin_path) != full_path:
            row.target_path, row.strm_rel_path = full_path, None
    if source_ref and (not row.source_ref_hash or row.source_kind in ("unknown", "organize")):
        row.source_kind = source_kind
        row.source_ref_hash = sha256(source_ref.encode()).hexdigest()
        row.source_ref_display = scrub_sensitive_text(source_ref.split("?", 1)[0], max_len=255)[:255]
        row.source_task_id = source_task_id
    if file_size:
        row.file_size = file_size
    if key:
        row.content_hash_algo, row.content_hash = key.algo, key.value
    if strm_rel_path:
        row.strm_rel_path = strm_rel_path
    db.flush()
    return row


def record_ingest(db: Session, *, account_id: int, drive_type: str, fid: str, full_path: str,
                  source_kind="unknown", source_ref="", source_task_id=None, file_size=0, previous_fid="", origin_path=None,
                  content_hash="", strm_rel_path=None, tmdb_id: int | None = None,
                  media_type: str | None = None, season: int | None = None, episode: int | None = None):
    def write():
        row = _upsert(
            db, account_id=account_id, drive_type=drive_type, fid=fid, full_path=full_path, file_size=file_size,
            key=fp.hash_key(drive_type, content_hash, file_size), source_kind=source_kind, source_ref=source_ref,
            source_task_id=source_task_id, strm_rel_path=strm_rel_path, previous_fid=previous_fid, origin_path=origin_path,
        )
        manual = source_kind == "manual_organize"
        if (tmdb_id and int(tmdb_id) > 0 and media_type in ("movie", "tv")
                and (manual or (row.status == "active" and row.identify_layer != "L6"))):
            row.tmdb_id, row.media_type = str(int(tmdb_id)), media_type
            row.season, row.episode = (season, episode) if media_type == "tv" else (None, None)
            row.identify_layer, row.identify_confidence = "L6" if manual else "L0", 1.0
            if manual:
                row.status, row.revoked_at, row.revoked_reason = "active", None, None
                row.target_path, row.strm_rel_path = full_path, strm_rel_path
        return row

    return _write(db, write)


def record_task_saves(db, account_id, task, saved, task_data=None):
    """Use only final destination IDs from this transfer, even outside the library cache."""
    from app.services.media_parser import is_video_filename

    account = db.get(DriveAccount, account_id)
    if not account:
        return
    from app.services import drama_autosource_ephemeral as ephemeral
    data = task_data or ephemeral.runtime_data(task)
    base = data.get("savepath") or task.savepath or "/"
    for item in saved:
        name = item.get("target_name") or item.get("origin_name")
        if not item.get("saved_fid") or not is_video_filename(name):
            continue
        record_ingest(db, account_id=account_id, drive_type=account.drive_type, fid=item["saved_fid"],
                      full_path=str(PurePosixPath(base) / (item.get("relative_dir") or "") / name),
                      source_kind="drama_follow" if task.task_type == "drama" else "share_transfer",
                      source_ref=ephemeral.receipt_ref(data, item) or f"task/{task.id}", source_task_id=task.id, tmdb_id=task.tmdb_id,
                      media_type=task.tmdb_media_type, season=item.get("season"), episode=item.get("episode"))


def relocate_lineage(db, account, previous_fid, old, new_fid, new, *, replaced_fid=""):
    previous_fid = live_cache_fid(previous_fid, old, account.drive_type)
    new_fid = live_cache_fid(new_fid, new, account.drive_type)
    if replaced_fid and replaced_fid not in (previous_fid, new_fid):
        replaced = db.scalar(select(Lineage).where(Lineage.lineage_key_hash ==
            lineage_key_hash(account.id, account.drive_type, replaced_fid)).with_for_update())
        if replaced:
            replaced.status, replaced.strm_rel_path = "superseded", None
    from app.services.dl302_strm import load_effective_strm_config

    row = db.scalar(select(Lineage).where(Lineage.account_id == account.id,
        Lineage.lineage_key_hash == lineage_key_hash(account.id, account.drive_type, previous_fid, old)))
    if not row:
        return
    if row.target_path and row.target_path != old:
        return
    cfg = load_effective_strm_config(db, create_if_missing=False)
    dest = _upsert(db, account_id=account.id, drive_type=account.drive_type, fid=new_fid, full_path=new,
                   previous_fid=previous_fid, file_size=row.file_size, key=None, source_kind=row.source_kind)
    dest.target_path, dest.strm_rel_path = new, _strm_path(account, cfg, new)


def record_manual_moves(db, account_id, results):
    from app.services.dl302_strm import load_effective_strm_config

    saved = [r for r in results if r.get("status") == "success" and r.get("tmdb_id") and r.get("fid")]
    if not saved or not (account := db.get(DriveAccount, account_id)):
        return
    config = load_effective_strm_config(db, create_if_missing=False)
    for item in saved:
        target = item["target_path"]
        record_ingest(db, account_id=account_id, drive_type=account.drive_type, fid=item["fid"],
                      full_path=target, strm_rel_path=_strm_path(account, config, target),
                      previous_fid=item.get("previous_fid", ""), origin_path=item.get("origin_path"),
                      source_kind="manual_organize", tmdb_id=item["tmdb_id"], media_type=item["media_type"],
                      season=item.get("season"), episode=item.get("episode"))


def _source_kind(trigger):
    for token, kind in (("telegram", "telegram"), ("tg_", "telegram"), ("mp_push", "mp_push"),
                        ("moviepilot", "mp_push"), ("drama", "drama_follow"), ("offline", "offline"),
                        ("transfer", "share_transfer"), ("share", "share_transfer"), ("upload", "manual_upload"),
                        ("organize", "organize")):
        if token in trigger.lower():
            return kind
    return "unknown"


def _strm_path(account, config, target):
    from app.services import dl302_strm as strm

    from app.services.dl302_settings import extract_strm_preserve_scan_root
    from app.services.dl302_strm_parts.streaming_writer import scope_scan_output

    for source in strm.list_account_strm_sources(config, account, include_staging=False):
        relative = strm._to_relative_media_path(target, source.scan_base_path)
        if not relative or PurePosixPath(target).suffix.lower() not in source.allowed_exts:
            continue
        output = strm._media_path_to_strm_relative_path(relative)
        output = scope_scan_output(strm.extract_dl302_strm_output_subdir(account), source.scan_base_path,
                                   output, extract_strm_preserve_scan_root(account))
        if config.get("strm_mode") != "auto" and config.get("strm_layout") != "flat":
            output = strm._join_relative_output(strm._sanitize_path_segment(account.name), output)
        parts = [part for part in PurePosixPath(output).parts if part not in ("/", ".", "..")]
        return "/".join(strm._safe_strm_path_parts(parts))
    return None


def record_batch(db, batch, trigger, *, tmdb_id: int | None = None, media_type: str | None = None,
                 season: int | None = None, episode: int | None = None):
    """Use exact cache entries only. A debounced batch may contain several source types."""
    from app.services.dl302_strm import load_effective_strm_config

    def write():
        account = db.get(DriveAccount, batch.account_id)
        if not account:
            return 0
        config = load_effective_strm_config(db, create_if_missing=False)
        count = 0
        default_identity = dict(tmdb_id=tmdb_id, media_type=media_type, season=season, episode=episode)
        paths = batch.changed_paths
        for start in range(0, len(paths), 400):
            group = set(paths[start:start + 400])
            rows = db.scalars(select(Entry).where(Entry.account_id == account.id, Entry.is_dir.is_(False),
                                                  Entry.full_path.in_(group)))
            for entry in rows:
                if entry.full_path not in group or not entry.fid:
                    continue
                event, ref, task_id, identity = batch.lineage_refs.get(entry.full_path, (trigger, "", None, {}))
                row = record_ingest(
                    db, account_id=account.id, drive_type=account.drive_type,
                    fid=live_cache_fid(entry.fid, entry.full_path, account.drive_type),
                    full_path=entry.full_path, file_size=entry.size or 0, content_hash=entry.content_hash,
                    source_kind=_source_kind(event), source_ref=ref or event, source_task_id=task_id,
                    strm_rel_path=_strm_path(account, config, entry.full_path),
                    **(identity or default_identity),
                )
                count += int(row is not None)
        return count

    return _write(db, write) or 0


def _trust(item, state):
    if item.is_override or item.identify_stage == "manual":
        return "L6", 1.0
    stage = item.identify_stage
    confidence = float(state.get("confidence") or 0)
    if stage == "tmdb" and not state.get("learned_alias_hit"):
        if str(state.get("tmdb_id")) != str(item.tmdb_id) or state.get("stage") != stage:
            return "L3", 0.0
        if state.get("episode_range") or state.get("is_pack"):
            return "L3", 0.0
        reason = state.get("reason") or ""
        if ("无效或已删除" not in reason
                and any(label in reason for label in ("显式标记强锁", "全局识别词强锁", "同目录 .nfo 复用"))):
            return "L2", confidence
        if float(state.get("tmdb_score") or 0) >= 0.85:
            return "L5", confidence
        return "L3", 0.0
    return {"lineage": "L0", "fingerprint": "L1", "ai": "L5"}.get(stage, "L3"), confidence


def record_applied(db, account_id, item, record, outcome):
    from app.services.dl302_strm import load_effective_strm_config

    def write():
        account = db.get(DriveAccount, account_id)
        if not account:
            return None
        drive = account.drive_type
        size = (record.size or 0) if record else 0
        state = json.loads(record.identified_json or "{}") if record else {}
        layer, confidence = _trust(item, state)
        digest = getattr(item, "content_hash", "") or getattr(record, "content_hash", "")
        previous = live_cache_fid(item.fid, item.origin_path, drive)
        key = fp.resolve_hash(db, account_id=account_id, drive_type=drive, fid=previous, file_size=size,
                              content_hash=digest)
        fid = live_cache_fid(outcome.applied_file_fid or previous, outcome.dest_path, drive)
        if not key and fid != previous:
            key = fp.resolve_hash(db, account_id=account_id, drive_type=drive, fid=fid, file_size=size)
        config = load_effective_strm_config(db, create_if_missing=False)
        row = _upsert(db, account_id=account_id, drive_type=drive, fid=fid, full_path=outcome.dest_path,
                      file_size=size, key=key, source_kind="organize", origin_path=item.origin_path, previous_fid=previous,
                      strm_rel_path=_strm_path(account, config, outcome.dest_path))
        if outcome.replaced_old_fid and outcome.replaced_old_fid != fid:
            old_key = lineage_key_hash(account_id, drive, outcome.replaced_old_fid)
            old = db.scalar(select(Lineage).where(Lineage.lineage_key_hash == old_key).with_for_update())
            if old is not None:
                old.status, old.strm_rel_path = "superseded", None
        if row.status == "revoked" and layer != "L6":
            return row
        row.target_path = outcome.dest_path
        row.tmdb_id = str(item.tmdb_id) if item.tmdb_id else None
        row.media_type, row.season, row.episode = item.media_type, item.season, item.episode
        row.identify_layer, row.identify_confidence = layer, confidence
        row.status, row.revoked_at, row.revoked_reason = "active", None, None
        if not key:
            key = fp.hash_key(drive, row.content_hash, row.file_size, algo=row.content_hash_algo)
        fp.record_fingerprint(db, key, tmdb_id=row.tmdb_id, media_type=item.media_type, title=item.title,
                              season=item.season, episode=item.episode, trust_layer=layer, confidence=confidence,
                              ai_fallback=item.identify_stage == "ai", source_lineage_id=row.id)
        return row

    if account_id and outcome.status == "applied" and outcome.dest_path and not outcome.error:
        return _write(db, write)
    return None


def find_for_revoke(db, *, account_id=None, fid="", strm_rel_path=""):
    """A path must uniquely identify a file even under a case-insensitive MySQL collation."""
    if account_id and fid:
        predicates = (Lineage.account_id == account_id,
                      (Lineage.fid == fid) | (Lineage.target_path == fid) | (Lineage.origin_path == fid))
    elif strm_rel_path:
        predicates = (Lineage.strm_rel_path == strm_rel_path,)
    else:
        return None, False
    rows = db.scalars(select(Lineage).where(Lineage.status != "superseded", *predicates).limit(2).with_for_update()
                      .execution_options(populate_existing=True)).all()
    if len(rows) != 1:
        return None, len(rows) > 1
    row = rows[0]
    if account_id and fid:
        if fid not in (row.fid, row.target_path, row.origin_path):
            return None, False
    elif row.strm_rel_path != strm_rel_path:
        return None, False
    return row, False


def revoke_lineage(db, row):
    row.status, row.revoked_reason, row.revoked_at = "revoked", "manual_rematch", datetime.now(timezone.utc)
    db.flush()
