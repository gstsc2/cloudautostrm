"""Last, serial step of SHA1 cache sync. Only the worker may replace a sidecar."""
from __future__ import annotations

import logging
import math
import re

from sqlalchemy import select

from app.core.playback_contract import HIGH_RISK_OFFLOAD_SOURCE_DRIVES, resolve_dl2_drive_key
from app.db.session import session_scope
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache as Entry
from app.services import media_head_probe, mediainfo_sha1_cache as cache, mediainfo_sync as sync

logger = logging.getLogger(__name__)


def _target(anchor, types):
    """Verified file identity or one exact local path. Never resolve an arbitrary STRM URL."""
    if not anchor or not anchor.drive:
        return None
    if anchor.aid and anchor.aid in types and resolve_dl2_drive_key(types[anchor.aid]) != anchor.drive:
        return None
    signed = anchor.verified and anchor.aid and anchor.fid
    stmt = select(Entry.account_id, Entry.drive_type, Entry.fid, Entry.full_path, Entry.size).where(
        Entry.is_dir.is_(False), Entry.fid == anchor.fid if signed else Entry.full_path == anchor.path,
    )
    if anchor.aid:
        stmt = stmt.where(Entry.account_id == anchor.aid)
    with session_scope(auto_commit=False) as db:
        rows = db.execute(stmt.limit(2)).all()
    if not rows and signed:
        return anchor.aid, anchor.path, anchor.size
    if len(rows) != 1:
        return None
    row = rows[0]
    if (not signed and row.full_path != anchor.path) or (anchor.fid and row.fid != anchor.fid):
        return None
    if anchor.size and row.size and row.size != anchor.size:
        return None
    if resolve_dl2_drive_key(types.get(row.account_id) or row.drive_type or "") != anchor.drive:
        return None
    return row.account_id, row.full_path, row.size or anchor.size


def _codec(raw):
    name = str(raw or "")
    if not re.fullmatch(r"[A-Za-z0-9._/+ -]{1,64}", name):
        return None
    return {"V_MPEG4/ISO/AVC": "h264", "avc1": "h264", "V_MPEGH/ISO/HEVC": "hevc",
            "hvc1": "hevc", "hev1": "hevc", "V_AV1": "av1", "av01": "av1",
            "V_VP9": "vp9", "A_AAC": "aac", "mp4a": "aac"}.get(name, name.strip())


def _payload(head, size):
    duration, video = head.duration_sec, head.video
    codec = _codec(video.get("codec"))
    w, h = video.get("width"), video.get("height")
    if (not codec or not w or not h or not duration or not math.isfinite(duration)
            or not 0 < duration <= 259200 or not 0 < w <= 16384 or not 0 < h <= 16384):
        return None
    streams = [{"Type": "Video", "Codec": codec, "Width": w, "Height": h, "IsExternal": False}]
    for audio in head.audio:
        if sound := _codec(audio.get("codec")):
            streams.append({"Type": "Audio", "Codec": sound, "IsExternal": False})
    source = {"Container": head.container, "RunTimeTicks": round(duration * 10_000_000),
              "MediaStreams": streams, "IsExternal": False}
    payload = {"source": "local_head_probe", "duration": duration, "width": w, "height": h,
               "MediaSources": [source]}
    if size and size > 0:
        payload["bit_rate"] = round(size * 8 / duration)
        source.update(Size=size, Bitrate=payload["bit_rate"])
    return payload


def _eligible(base, rel, overwrite, control, report):
    if not cache._eligible(base, rel, overwrite, control, report):
        return False
    # The local probe must also leave an incomplete or custom sidecar untouched.
    if not overwrite and sync._mediainfo_sidecar_path(base / rel).exists():
        report["skipped_existing"] += 1
        control.handled.add(rel)
        return False
    return True


def run_head_fallback(config, base, rels, prefix, types, control, report, overwrite, dry_run, *, start, end):
    report.update(head_probe_written=0, head_probe_skipped=0, head_probe_failed=0, skipped_head_insufficient=0)
    attempts = 0
    for index, rel in enumerate(rels):
        control.check()
        if attempts >= config.local_head_probe_max_files:
            break
        if rel in control.handled:
            continue
        if not _eligible(base, rel, overwrite, control, report):
            report["head_probe_skipped"] += 1
            continue
        path = base / rel
        anchor = cache._read_anchor(path, prefix)
        if not anchor or (config.local_head_probe_skip_high_risk and anchor.drive in HIGH_RISK_OFFLOAD_SOURCE_DRIVES):
            report["head_probe_skipped"] += 1
            continue
        target = _target(anchor, types)
        if not target:
            report["head_probe_skipped"] += 1
            continue
        account_id, full_path, size = target
        attempts += 1
        control.publish("head_probe", start + index * (end - start) // len(rels))
        # No open job session during HTTP. A cancelled background call can never write.
        head = control.call(media_head_probe.probe_head, None, account_id=account_id,
                            drive_type=anchor.drive, rel_path=full_path, include_subtitles=False)
        control.check()
        if not head.ok and head.error not in ("no metadata", "invalid header"):
            report["head_probe_failed"] += 1
            report["partial"] = True
            logger.warning("MediaInfo head probe failed, attempt=%d", attempts)
            continue
        payload = _payload(head, size) if head.ok else None
        if not payload:
            report["skipped_head_insufficient"] += 1
            report["head_probe_skipped"] += 1
            continue
        if (not _eligible(base, rel, overwrite, control, report)
                or cache._read_anchor(path, prefix) != anchor or _target(anchor, types) != target):
            report["head_probe_skipped"] += 1
            continue
        sidecar = sync._mediainfo_sidecar_path(path)
        exists = sidecar.exists()
        control.check()
        if dry_run:
            action = "overwrite" if exists else "create"
            report["would_" + action] += 1
            if len(report["planned_samples"]) < 15:
                report["planned_samples"].append({"path": rel, "action": action, "source": payload["source"]})
        elif sync._write_sidecar(sidecar, payload, base, report):
            report["head_probe_written"] += 1
            report["written"] += 1
            report["created"] += int(not exists)
        else:
            control.check()
            report["head_probe_failed"] += 1
            continue
        control.handled.add(rel)
    if report["head_probe_failed"]:
        report["partial"] = True
        if not (report["head_probe_written"] or report["ff_cache_hits"] or report["planned_samples"]):
            report["ok"] = False
        report["message"] = f"读取视频头或写入侧车失败 {report['head_probe_failed']} 项"
    control.publish("head_probe", end)
