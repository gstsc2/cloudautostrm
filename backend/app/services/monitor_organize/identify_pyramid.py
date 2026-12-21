"""Optional monitor-only identities. The planner supplies override-free snapshots."""
from __future__ import annotations

from dataclasses import dataclass
import logging
from pathlib import Path, PurePosixPath

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.core.net_safety import is_path_within
from app.core.playback_contract import HIGH_RISK_OFFLOAD_SOURCE_DRIVES, resolve_dl2_drive_key
from app.db.session import worker_read_session
from app.models.drive_account import DriveAccount
from app.services.media_lineage import fingerprints, store

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PyramidContext:
    account_id: int
    drive_type: str
    fid: str
    full_path: str
    file_size: int
    content_hash: str = ""
    probe_enabled: bool = False
    is_local: bool = False
    local_root: str = ""


def bind_context(db, ctx, todo, identify_fn):
    """Never pass ORM rows or the runner session to a parallel worker."""
    if not todo:
        return identify_fn
    from app.services.mediainfo_sha1_cache import MediaInfoCacheConfig, _read_config

    try:
        account = (0, "local") if ctx.is_local else db.execute(
            select(DriveAccount.id, DriveAccount.drive_type).where(DriveAccount.name == ctx.source.account_name)
        ).one_or_none()
        if not account:
            return identify_fn
    except SQLAlchemyError as exc:
        logger.warning("Identity context unavailable (%s)", type(exc).__name__)
        return identify_fn

    try:
        config = _read_config(db)
    except (SQLAlchemyError, ValueError) as exc:
        logger.warning("Header hints disabled (%s)", type(exc).__name__)
        config = MediaInfoCacheConfig()
    account_id, drive_type = account
    risk = not ctx.is_local and resolve_dl2_drive_key(drive_type) in HIGH_RISK_OFFLOAD_SOURCE_DRIVES
    probe = config.local_head_probe_enabled and not (risk and config.local_head_probe_skip_high_risk)
    if ctx.is_local and not probe:
        return identify_fn
    snapshots = {}
    for record in todo:
        fid = str(record.fid or "")
        if not fid or fid in ctx.overrides_by_fid:
            continue
        path = str(PurePosixPath(ctx.source.dir_path) / record.rel_path.lstrip("/"))
        snapshots[fid] = PyramidContext(
            account_id, drive_type, fid, path, int(record.size or 0),
            getattr(record, "content_hash", "") or "", probe and len(snapshots) < config.local_head_probe_max_files,
            is_local=ctx.is_local, local_root=ctx.source.dir_path if ctx.is_local else "",
        )

    def identify_with_context(**kwargs):
        return identify_fn(pyramid_ctx=snapshots.get(kwargs.get("current_fid")), **kwargs)

    return identify_with_context


def pre_identify(db, ctx: PyramidContext | None):
    from app.services.monitor_organize.identify import IdentifyResult

    if db is None or ctx is None or not ctx.account_id or not (ctx.fid or ctx.full_path):
        return None
    args = dict(account_id=ctx.account_id, drive_type=ctx.drive_type, fid=ctx.fid,
                file_size=ctx.file_size, content_hash=ctx.content_hash)
    try:
        with worker_read_session(db) as reader:
            row = store.lookup_lineage(reader, full_path=ctx.full_path, **args)
            stage, title, confidence = "lineage", None, 0.99
            if not row:
                row = fingerprints.lookup_fingerprint(reader, fingerprints.resolve_hash(reader, **args))
                if not row:
                    return None
                stage, title, confidence = "fingerprint", row.title, 0.97
        if row.media_type not in ("movie", "tv") or not str(row.tmdb_id).isdecimal() or not int(row.tmdb_id):
            return None
        return IdentifyResult(
            tmdb_id=row.tmdb_id, media_type=row.media_type, season=row.season, episode=row.episode,
            stage=stage, title=title, confidence=confidence, cache_hit=True, cache_source=stage,
            reason="命中入库记录" if stage == "lineage" else "命中文件指纹",
        )
    except SQLAlchemyError as exc:
        logger.warning("Identity lookup unavailable (%s)", type(exc).__name__)
        return None


def apply_hit(result, hit, must_confirm, *, db=None):
    """Preserve parsed editions, split/pack guards and other per-file metadata."""
    result.stage, result.confidence, result.tmdb_id = hit.stage, hit.confidence, hit.tmdb_id
    result.cache_hit, result.cache_source = True, hit.stage
    result.title, result.media_type = hit.title or result.title, hit.media_type
    if hit.media_type == "tv":
        result.season = hit.season if hit.season is not None else result.season
        result.episode = hit.episode if hit.episode is not None else result.episode
    else:
        result.season = result.episode = None
    if db is not None:
        from app.services.monitor_organize.identify import _candidate_year, _details_to_classify, _fetch_details

        details = _fetch_details(db, media_type=hit.media_type, tmdb_id=int(hit.tmdb_id))
        if details:
            result.title = details.get("name") or details.get("title") or result.title
            result.year = _candidate_year(details) or result.year
            result.details = _details_to_classify(details)
    result.reason = "；".join(filter(None, (result.reason, hit.reason)))
    result.needs_confirm = bool(must_confirm or not result.title or "/" in result.title or "\\" in result.title
                                or (hit.media_type == "tv" and result.episode is None))
    return result


def apply_head_hint(db, ctx, result, parse):
    if not ctx or not ctx.probe_enabled or not result.needs_confirm:
        return
    from app.services.media_head_probe import HEAD_BYTES, parse_head, probe_head
    from app.services.media_parser import parse_media_path

    if ctx.is_local:
        try:
            path = Path(ctx.full_path).resolve(strict=True)
            if ctx.local_root and not is_path_within(path, Path(ctx.local_root).resolve(), strict_child=True):
                return
            if not path.is_file():
                return
            with path.open("rb") as stream:
                hint = parse_head(stream.read(HEAD_BYTES))
        except (OSError, RuntimeError, ValueError) as exc:
            logger.debug("Local header unavailable (%s)", type(exc).__name__)
            return
    else:
        probe_db = None if db is None or db.info.get("short_worker_reads") else db
        hint = probe_head(probe_db, account_id=ctx.account_id, drive_type=ctx.drive_type,
                          rel_path=ctx.full_path, include_subtitles=False)
    if hint.ok:
        result.details["head_probe"] = hint
        title = hint.embedded_title
        if title and not parse.alt_title and "/" not in title and "\\" not in title:
            cleaned = parse_media_path(title, treat_as_path=False).clean_title
            if cleaned:
                parse.alt_title = result.alt_title = cleaned
