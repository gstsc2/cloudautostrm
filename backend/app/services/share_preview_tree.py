"""Bounded traversal for season packs. Keep a common parent for whole-pack transfers."""
from __future__ import annotations

from collections import deque
from datetime import datetime
import logging
import os
import re

from app.extensions.adapters.preview_budget import DirectoryBudget, PreviewBudgetExhaustedError
from app.extensions.runtime.drama_orchestrator.season_subdir import explicit_season, season_dir_number
from app.services import drama_variety as variety
from app.services.drama_share_expiry import share_failure_message, share_response_status
from app.services.media_parser.types import ARCHIVE_EXTS, VIDEO_EXTS_WITH_CAS
from app.services.share_preview_outcome import scan_outcome

logger = logging.getLogger(__name__)
# F-06: 严禁把 .zip 等压缩包混入视频扩展名，彻底阻断 0 视频压缩包僵尸分享链绕过
_VIDEO_EXTS = VIDEO_EXTS_WITH_CAS
_ARCHIVE_EXTS = ARCHIVE_EXTS | {".tar", ".gz", ".tgz", ".bz2", ".xz", ".zst", ".cab"}

# REG-01: 目录跳过正则与文件级样片/预告正则彻底拆分，所有英文词均带词边界，避免误杀正片剧名/电影名
_SKIP = re.compile(
    r"花絮|预告|特典|番外|彩蛋|加更"
    r"|幕后(?:花絮|特辑|制作|采访|纪录片)|(?<![\u4e00-\u9fff])幕后(?![\u4e00-\u9fff])"
    r"|(?<![A-Za-z0-9])(?:extras?|trailers?|specials|samples?|bonus|teaser|preview|promo)(?![A-Za-z0-9])"
    r"|^(?:[\d._\-\s\[\]()\u3010\u3011]*special[\d._\-\s\[\]()\u3010\u3011]*)$",
    re.I,
)
_FILE_SKIP = re.compile(
    r"(?<![A-Za-z0-9])(?:samples?|trailers?|teasers?|previews?|promos?|ncop|nced)(?![A-Za-z0-9])"
    r"|样片|试看片段|预告片|先导预告|终极预告|片花"
    r"|(?:^|[._\-\s\[\(\u3010])花絮(?:$|[._\-\s\]\)\u3011\d])",
    re.I,
)


def _bool_is_dir(item):
    for key in ("is_dir", "isdir", "dir"):
        if item.get(key) is not None:
            return str(item[key]).lower() in ("1", "true")
    for key in ("kind", "type", "file_type"):
        value = str(item.get(key))
        if value in ("folder", "dir", "directory", "0"):
            return True
        if value in ("file", "1"):
            return False
    return False


def _pick_name(item):
    keys = ("file_name", "server_filename", "fileName", "name", "title", "fid", "fs_id")
    return next((str(item[k]) for k in keys if item.get(k)), "")


def _pick_fid(payload: dict) -> str:
    return str(payload.get("fid") or payload.get("fs_id") or payload.get("file_id") or payload.get("id") or payload.get("fileId") or "")


def _pick_updated_at(payload: dict):
    return payload.get("updated_at") or payload.get("update_time") or payload.get("mtime") or payload.get("modified_at")


def _pick_size(payload: dict) -> int | None:
    if payload.get("size") is None:
        return None
    try:
        return int(payload.get("size"))
    except (TypeError, ValueError) as exc:
        logger.debug("parse preview size failed: %s", exc)
        return None


def _is_video_name(name):
    return os.path.splitext(name)[1].lower() in _VIDEO_EXTS


def is_archive_name(name):
    return os.path.splitext(name.strip())[1].lower() in _ARCHIVE_EXTS or bool(
        re.search(r"\.(?:zip|rar|7z)\.\d{3}$", name, re.I)
    )


def _is_main_video_name(name):
    if not _is_video_name(name):
        return False
    stem = os.path.splitext(str(name or "").strip())[0]
    return not _FILE_SKIP.search(stem)


def _is_primary(name, folders=()):
    return bool(name and _is_main_video_name(name) and not variety.excluded(name, folders))


def _to_ts(v):
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        try:
            return datetime.fromisoformat(str(v)).timestamp()
        except (ValueError, OverflowError, OSError) as exc:
            logger.debug("Invalid preview timestamp (%s)", type(exc).__name__)
            return None


def main_episode_pairs(names, *, season=None) -> set[tuple[int, int]]:
    from app.services.library_episode_dedup import extract_episode_signature
    from app.services.task_savepath_snapshot import is_main_episode_name

    slots = set()
    for name in names:
        if not _is_primary(name) or not is_main_episode_name(name) or variety.part_of(name):
            continue
        sig = extract_episode_signature(name)
        if sig.get("episode"):
            sn = explicit_season(name)
            if sn is None:
                sn = season if season is not None else sig.get("season")
            slots.add((int(sn if sn is not None else 1), int(sig["episode"])))
    return slots


def _children(dirs, has_videos):
    seasons, wrappers = [], []
    for item in dirs:
        name = _pick_name(item)
        number = None if variety.season_pack(name) else season_dir_number(name)
        if _SKIP.search(name):
            continue
        if number is not None:
            seasons.append((item, number))
        else:
            wrappers.append(item)
    if seasons or has_videos or not wrappers:
        return seasons
    # Preserve the single-chain fallback for ordinary share wrappers.
    return [(max(wrappers, key=lambda d: _to_ts(_pick_updated_at(d)) or 0), None)]


class ShareListingError(ValueError):
    """Explicit provider failure, distinct from a transport or parsing exception."""


def preview_failure_message(response, fallback):
    return share_failure_message(response, fallback) if isinstance(response, dict) else fallback


def incomplete_response(response, count=None):
    if not isinstance(response, dict):
        return True
    if response.get("metadata") is not None and not isinstance(response["metadata"], dict):
        return True
    data = response.get("data")
    for block in (response, data, response.get("metadata"), data.get("metadata") if isinstance(data, dict) else None):
        if not isinstance(block, dict):
            continue
        for key in ("has_more", "hasMore", "has_next", "hasNext", "truncated", "sampled", "partial",
                    "incomplete", "timed_out", "timeout", "next_cursor", "nextCursor", "next_page_token",
                    "nextPageToken", "is_truncated", "isTruncated", "has_more_page", "hasMorePage"):
            if str(block.get(key, "")).lower() not in {"", "0", "false", "none"}:
                return True
        for key in ("preview_complete", "complete", "is_complete", "isComplete"):
            if key in block and str(block[key]).lower() not in {"true", "1"}:
                return True
        if count is not None:
            for key in ("total", "_total", "total_count", "totalCount"):
                total = block.get(key)
                if total is not None and (len(str(total)) > 16 or not str(total).isdecimal() or int(total) > count):
                    return True
    return False


def _listing(budget, adapter, pwd_id, stoken, fid):
    detail = budget.detail(adapter, pwd_id, stoken, fid)
    if budget.truncated:
        raise PreviewBudgetExhaustedError("分享目录预览预算超限")
    if isinstance(detail, dict) and (detail.get("code") not in (None, 0, "0") or share_response_status(detail)):
        if incomplete_response(detail) or str(fid or "0") not in ("0", "root", "/"):
            budget.truncated = True
        raise ShareListingError(preview_failure_message(detail, "获取分享详情失败"))
    data = detail.get("data") if isinstance(detail, dict) else None
    items = data.get("list") if isinstance(data, dict) else None
    if not isinstance(items, list) or any(not isinstance(x, dict) for x in items):
        budget.truncated = True
        raise ValueError("分享目录响应不完整")
    if (incomplete_response(detail, len(items)) or detail.get("success") is False
            or any(not _pick_name(item) for item in items)):
        budget.truncated = True
    return items


def file_digests(item):
    """保留所有有效摘要。分片标记和弱校验值不能作为文件指纹。"""
    get = item.get if isinstance(item, dict) else lambda key: getattr(item, key, None)
    values = list(get("digests") or ())
    for key in ("sha1", "sha", "sha256", "md5", "etag", "Etag", "ETag", "content_hash"):
        values.append((key, get(key)))
    found = []
    for key, raw in values:
        value = str(raw or "").strip().lower()
        if value.startswith('"') and value.endswith('"'):
            value = value[1:-1]
        algo = {32: "md5", 40: "sha1", 64: "sha256"}.get(len(value))
        if not algo or not re.fullmatch("[0-9a-f]+", value):
            continue
        if key not in (algo, "content_hash", "etag", "Etag", "ETag") and not (key == "sha" and algo == "sha1"):
            continue
        if (algo, value) not in found:
            found.append((algo, value))
    return found


def _describe_video(hit, number, ep, folders):
    name = _pick_name(hit)
    digests = file_digests(hit)
    return dict(fid=_pick_fid(hit) or None, name=name, size=_pick_size(hit), relpath="/".join([*folders, name]),
                updated_at=_pick_updated_at(hit), season=number, episode=ep or None, digests=digests, **dict(digests))


def resolve_latest_video(adapter, pwd_id, stoken, start_fid, *, budget=None):
    budget = budget or DirectoryBudget()
    parent = str(start_fid or "").strip()
    queue = deque([(parent, 0, None, [])])
    derivatives, recent, paths, best = [], None, {}, None
    period_paths, primary_files = {}, []
    seen = {parent or "0", "0", "root", "/"}
    samples, slots, roots = [], set(), []
    count = size = largest = archive_count = 0
    reasons = set()
    branched = False
    while queue:
        fid, depth, season, folders = queue.popleft()
        try:
            items = _listing(budget, adapter, pwd_id, stoken, fid)
        except Exception as exc:
            if not depth and not budget.truncated and fid in ("", "0", "root", "/"):
                raise
            logger.debug("Incomplete share listing at depth %s (%s)", depth, type(exc).__name__)
            if isinstance(exc, PreviewBudgetExhaustedError):
                reasons.add("directory_budget")
            else:
                reasons.add("subdirectory_error" if depth or fid not in ("", "0") else "invalid_listing")
            break
        dirs = [x for x in items if _bool_is_dir(x)]
        if not depth:
            roots = [_pick_name(x) for x in dirs[:8]]
        has_videos = False
        for item in items:
            name = _pick_name(item)
            if _bool_is_dir(item):
                continue
            if is_archive_name(name):
                archive_count += 1
                continue
            if not _is_video_name(name):
                continue
            ts = _to_ts(_pick_updated_at(item)) or 0
            if recent is None or ts > recent[0]:
                recent = ts, item
            if not _is_primary(name, folders):
                derivatives.append((ts, name))
                continue
            has_videos = True
            length = max(0, _pick_size(item) or 0)
            count += 1
            size += length
            largest = max(largest, length)
            number = explicit_season(name)
            if number is None:
                number = season
            period = variety.period_evidence(name, folders)
            if period:
                number = period.season
                if len(period_paths) < 256 or name in period_paths:
                    period_paths[name] = folders
                else:
                    reasons.add("period_limit")
            pairs = main_episode_pairs([name], season=number)
            slots.update(pairs)
            episode = period.episode if period else max((e for _, e in pairs), default=0)
            item = _describe_video(item, number, episode, folders)
            primary_files.append(item)
            rank = (bool(episode), number if number is not None else 1, episode, ts)
            if best is None or rank > best[0]:
                best = rank, item, number, episode
            samples.append(((ts, rank), item, number, episode))
            if name in paths and paths[name] != folders:
                paths[name] = []
            else:
                paths[name] = folders
        samples.sort(key=lambda x: x[0], reverse=True)
        del samples[10:]
        children = _children(dirs, has_videos)
        potential = sum(not _SKIP.search(_pick_name(d)) for d in dirs)
        if len(children) < potential:
            reasons.add("unvisited_branches")
        if not branched:
            parent = fid
            branched = potential > 1 or bool(has_videos and children)
        for child, number in children:
            child_id = _pick_fid(child).strip()
            if not child_id:
                reasons.add("missing_fid")
                continue
            if child_id in seen:
                reasons.add("cyclic_fid")
                continue
            if depth >= budget.MAX_DEPTH:
                reasons.add("depth_limit")
                continue
            if len(queue) >= budget.remaining:
                reasons.add("directory_budget")
                continue
            seen.add(child_id)
            if number is None and not variety.season_pack(_pick_name(child)):
                number = explicit_season(_pick_name(child))
            queue.append((child_id, depth + 1, season if number is None else number, [*folders, _pick_name(child)]))
        if budget.truncated:
            reasons.add("truncated")
            break

    latest = dict(samples[0][1]) if samples else None
    if latest and latest["episode"] is None and not variety.part_of(latest["name"]):
        # Keep the legacy display fallback separate from verified slots.
        try:
            from app.extensions.runtime.guessit_fallback import guessit_episode_numbers

            sn, ep = guessit_episode_numbers(latest["name"], trace_tag="preview_batch")
            if sn is not None and ep is not None:
                latest["episode"] = ep
                if latest["season"] is None:
                    latest["season"] = sn
        except Exception as exc:
            logger.debug("Preview episode fallback skipped (%s)", type(exc).__name__)
    recent_item = recent[1] if recent else None
    uploaded = dict(name=_pick_name(recent_item), fid=_pick_fid(recent_item), size=_pick_size(recent_item),
                    updated_at=_pick_updated_at(recent_item)) if recent_item else None
    return parent, latest, dict(
        primary_files=primary_files, video_count=count, archive_count=archive_count, total_bytes=size, max_file_size=largest,
        sample_names=[_pick_name(item) for _, item, _, _ in samples], root_dir_names=roots,
        derivative_sample_names=[name for _, name in sorted(derivatives, reverse=True)[:10]],
        sample_directories={name: paths[name] for name in set(period_paths) |
                            {_pick_name(item) for _, item, _, _ in (samples + ([best] if best else []))}},
        latest_uploaded_video=uploaded, latest_primary_video=best[1] if best and best[3] else None,
        episode_pairs=sorted(slots), **scan_outcome(count, sorted(reasons), slots),
    )
