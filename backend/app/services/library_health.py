"""F-072: 媒体库健康周报服务（只读五类扫描：重复 / 低码率 / 无字幕 / 无封面 / 命名不规范）。

设计约束：
- 严格只读：绝不删除或修改网盘文件、.strm、library_repair 或媒体库记录。
- 零新建表：报告存入 operation_logs(module="library_health", action="weekly"|"manual", status="success", detail=json)。
- 零写锁阻塞：扫描持 heavy_write_slot() 但只用极短只读会话读快照，分析与磁盘遍历完全在事务外完成，不阻塞 /api/operation-logs/ack。
- 定时周报：每周一 08:07（Asia/Shanghai）自动执行并走 send_runtime() 发通知；无通知渠道或发送失败仅记 warning，不影响任务成功。
"""

from __future__ import annotations

from collections import defaultdict, deque
import csv
from datetime import datetime, timezone
from difflib import SequenceMatcher
import fnmatch
import io
import json
import logging
import os
from pathlib import Path
import posixpath
import re
import threading
import time
from typing import Any, Callable
import uuid
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, noload

from app.core.errors import not_found
from app.core.settings import settings
from app.db.session import SessionLocal, boost_sqlite_snapshot, release_after_scan, session_scope
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.operation_log import OperationLog
from app.services import dl302_strm, library_episode_dedup, operation_logs, task_heartbeat
from app.services.library_health_rules import (
    LibraryScope,
    build_stem_uniqueness_sets,
    group_library_roots,
    index_local_strm_tree_scoped,
    local_candidate_dirs,
    local_scope_path,
    managed_media_roots,
    normalize_library_root,
    is_valid_video_naming,
    resolve_mediainfo_path,
)
from app.services.notifications.sender import send_runtime

logger = logging.getLogger(__name__)

from app.services.media_parser.types import VIDEO_EXTS as _VIDEO_EXTS
_SUBTITLE_EXTS = {".srt", ".ass", ".ssa"}
_POSTER_EXACT_NAMES = {"poster.jpg", "folder.jpg", "fanart.jpg"}

_TV_NAMING_RE = re.compile(r"^.*\.S\d{2}E\d{2}.*\.(mkv|mp4)$", re.IGNORECASE)
_MOVIE_NAMING_RE = re.compile(r"^.*\.(?:19|20)\d{2}(\..*)?\.(mkv|mp4)$", re.IGNORECASE)
_SEASON_DIR_RE = re.compile(r"^(?:season\s*\d+|s\d{1,2}|第\s*\d+\s*季|specials?)$", re.IGNORECASE)
_TV_HINT_RE = re.compile(r"(?:[Ss]\d{1,2}[Ee]\d{1,4}|第\s*\d+\s*[集期话]|season\s*\d+|电视剧|剧集|综艺|动漫|番剧)", re.IGNORECASE)

_MOVIE_BITRATE_THRESHOLD_BPS = 8_000_000      # 8 Mbps (UHD / FHD 默认)
_TV_BITRATE_THRESHOLD_BPS = 4_000_000         # 4 Mbps (UHD / FHD 默认)
_MOVIE_SD_BITRATE_THRESHOLD_BPS = 3_000_000   # 3 Mbps (SD / 720p 及以下默认)
_TV_SD_BITRATE_THRESHOLD_BPS = 2_000_000      # 2 Mbps (SD / 720p 及以下默认)
_EST_GB_PER_HOUR_THRESHOLD = 1.2              # 无 mediainfo 仅做质量未知参考估算
_BYTES_PER_GB = float(1024 ** 3)
_DEFAULT_IGNORE_GLOBS = ("**/综艺/**", "**/预告/**", "**/花絮/**")
_ALL_CATEGORIES = (
    "duplicate",
    "low_bitrate",
    "quality_unknown",
    "no_subtitle",
    "unknown_subtitle",
    "no_poster",
    "bad_naming",
)

_JOB_LOCK = threading.Lock()
_JOBS: dict[str, dict[str, Any]] = {}
_JOB_ORDER: deque[str] = deque(maxlen=20)
_LATEST_FULL_REPORT: dict[str, Any] | None = None


def _env_float(env_name: str, settings_attr: str, fallback: float) -> float:
    raw = os.environ.get(env_name)
    if raw is not None and str(raw).strip() != "":
        try:
            v = float(str(raw).strip())
            if v > 0:
                return v
        except (TypeError, ValueError) as exc:
            logger.debug("invalid %s=%r: %s", env_name, raw, exc)
    try:
        v = float(getattr(settings, settings_attr, fallback))
        if v > 0:
            return v
    except (TypeError, ValueError) as exc:
        logger.debug("invalid settings.%s: %s", settings_attr, exc)
    return float(fallback)


def _load_bitrate_thresholds() -> dict[str, float]:
    """D-12（方案 B）：读取分档码率阈值（单位 Mbps），支持环境变量动态覆盖。"""
    return {
        "movie_min_mbps": _env_float("LIBRARY_HEALTH_MOVIE_MIN_MBPS", "library_health_movie_min_mbps", 8.0),
        "tv_min_mbps": _env_float("LIBRARY_HEALTH_TV_MIN_MBPS", "library_health_tv_min_mbps", 4.0),
        "movie_sd_min_mbps": _env_float("LIBRARY_HEALTH_MOVIE_SD_MIN_MBPS", "library_health_movie_sd_min_mbps", 3.0),
        "tv_sd_min_mbps": _env_float("LIBRARY_HEALTH_TV_SD_MIN_MBPS", "library_health_tv_sd_min_mbps", 2.0),
    }


def _parse_ignore_globs_raw(raw: Any) -> list[str]:
    """解析逗号分隔或 JSON 数组格式的忽略清单。"""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return [str(x).strip() for x in raw if str(x or "").strip()]
    text = str(raw).strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            arr = json.loads(text)
            if isinstance(arr, list):
                return [str(x).strip() for x in arr if str(x or "").strip()]
        except Exception as exc:
            logger.debug("parse LIBRARY_HEALTH_IGNORE_GLOBS json failed: %s", exc)
    return [part.strip() for part in re.split(r"[,;\n]+", text) if part.strip()]


def _load_ignore_rules(strm_root: Path, norm_root: str) -> tuple[list[str], list[str]]:
    """D-12（方案 B）：加载两级忽略清单，返回 (file_rules, env_rules)，文件级优先于 env。"""
    file_rules: list[str] = []
    candidates: list[Path] = []
    if strm_root:
        candidates.append(strm_root / ".healthignore")
        rel_root = norm_root.strip("/")
        if rel_root:
            candidates.append(strm_root / rel_root / ".healthignore")
    for p in candidates:
        try:
            if p.is_file():
                for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
                    s = line.strip()
                    if not s or s.startswith("#"):
                        continue
                    file_rules.append(s)
        except OSError as exc:
            logger.debug("read .healthignore %s failed: %s", p, exc)

    if "LIBRARY_HEALTH_IGNORE_GLOBS" in os.environ:
        env_raw: Any = os.environ.get("LIBRARY_HEALTH_IGNORE_GLOBS")
    else:
        env_raw = getattr(settings, "library_health_ignore_globs", ",".join(_DEFAULT_IGNORE_GLOBS))
    env_rules = _parse_ignore_globs_raw(env_raw)
    return file_rules, env_rules


def _glob_matches_path(full_path: str, norm_root: str, pattern: str) -> bool:
    pat = str(pattern or "").strip().replace("\\", "/")
    if not pat:
        return False
    fp = _norm_posix(full_path)
    rel = fp
    if norm_root != "/" and fp.lower().startswith(norm_root.lower() + "/"):
        rel = fp[len(norm_root):]
    rel_no_lead = rel.lstrip("/")
    base = posixpath.basename(fp)

    candidates = [fp, rel, rel_no_lead]
    if "/" not in pat:
        candidates.append(base)

    pat_variants = [pat]
    if pat.startswith("**/"):
        pat_variants.append(pat[3:])
    if pat.endswith("/**"):
        pat_variants.append(pat[:-3])

    for cand in candidates:
        cand_l = cand.lower()
        for pv in pat_variants:
            if not pv:
                continue
            if fnmatch.fnmatchcase(cand_l, pv.lower()):
                return True
    return False


def _is_ignored_path(full_path: str, norm_root: str, file_rules: list[str], env_rules: list[str]) -> bool:
    """判定路径是否命中忽略清单；`.healthignore` 优先级高于 env，支持 `!pattern` 反选。"""
    file_decision: bool | None = None
    for rule in file_rules:
        neg = rule.startswith("!")
        pat = rule[1:].strip() if neg else rule
        if _glob_matches_path(full_path, norm_root, pat):
            file_decision = not neg
    if file_decision is not None:
        return file_decision

    env_decision = False
    for rule in env_rules:
        neg = rule.startswith("!")
        pat = rule[1:].strip() if neg else rule
        if _glob_matches_path(full_path, norm_root, pat):
            env_decision = not neg
    return env_decision


def _resolve_resolution_tier(height: int | None) -> str:
    """按视频高度划分分辨率档位：>=2000 uhd, >=1000 fhd, <1000 sd, 缺失 unknown。"""
    if height is None or height <= 0:
        return "unknown"
    if height >= 2000:
        return "uhd"
    if height >= 1000:
        return "fhd"
    return "sd"


def _threshold_mbps_for(media_kind: str, resolution_tier: str, thresholds: dict[str, float]) -> float:
    is_sd = resolution_tier == "sd"
    if media_kind == "tv":
        return thresholds["tv_sd_min_mbps"] if is_sd else thresholds["tv_min_mbps"]
    return thresholds["movie_sd_min_mbps"] if is_sd else thresholds["movie_min_mbps"]


def _try_int_pos(val: Any) -> int | None:
    if val is None:
        return None
    try:
        n = int(float(str(val).strip()))
        return n if n > 0 else None
    except (TypeError, ValueError) as exc:
        logger.debug("_try_int_pos parse failed val=%r: %s", val, exc)
        return None


def _norm_posix(path: str) -> str:
    text = str(path or "").strip().replace("\\", "/")
    if not text:
        return "/"
    if not text.startswith("/"):
        text = "/" + text
    while "//" in text:
        text = text.replace("//", "/")
    return text.rstrip("/") or "/"


def _work_dir_of(file_path: str) -> str:
    parent = posixpath.dirname(_norm_posix(file_path))
    base = posixpath.basename(parent)
    if _SEASON_DIR_RE.match(base):
        grand = posixpath.dirname(parent)
        if grand and grand != "/":
            return grand
    return parent


def _classify_media_kind(full_path: str, filename: str) -> str:
    low_path = str(full_path or "").lower()
    if any(tok in low_path for tok in ("/电影/", "/movies/", "/movie/")):
        if not re.search(r"[Ss]\d{1,2}[Ee]\d{1,4}", filename):
            return "movie"
    if _TV_HINT_RE.search(full_path) or _TV_HINT_RE.search(filename):
        return "tv"
    return "movie"


def parse_mediainfo_file(path: Path) -> dict[str, Any] | None:
    """兼容解析 ffprobe / Emby / MediaInfo 输出的 *-mediainfo.json（含 width/height 分辨率）。"""
    try:
        raw = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
    except Exception as exc:
        logger.debug("parse mediainfo json failed path=%s err=%s", path, exc)
        return None
    if not isinstance(raw, dict):
        return None

    bit_rate: float | None = None
    duration_s: float | None = None
    subtitle_count = 0
    width: int | None = None
    height: int | None = None

    # 1) 顶层直接字段
    for key in ("bit_rate", "bitrate", "Bitrate", "overall_bit_rate"):
        val = raw.get(key)
        if val is not None:
            try:
                bit_rate = float(val)
                break
            except (TypeError, ValueError) as exc:
                logger.debug("parse mediainfo top bit_rate failed: %s", exc)
    for key in ("duration", "Duration", "duration_seconds"):
        val = raw.get(key)
        if val is not None:
            try:
                duration_s = float(val)
                break
            except (TypeError, ValueError) as exc:
                logger.debug("parse mediainfo top duration failed: %s", exc)
    for key in ("width", "Width", "video_width"):
        if width is None:
            width = _try_int_pos(raw.get(key))
    for key in ("height", "Height", "video_height"):
        if height is None:
            height = _try_int_pos(raw.get(key))

    # 2) ffprobe: format + streams
    fmt = raw.get("format")
    if isinstance(fmt, dict):
        if bit_rate is None and fmt.get("bit_rate") is not None:
            try:
                bit_rate = float(fmt["bit_rate"])
            except (TypeError, ValueError) as exc:
                logger.debug("parse mediainfo fmt bit_rate failed: %s", exc)
        if duration_s is None and fmt.get("duration") is not None:
            try:
                duration_s = float(fmt["duration"])
            except (TypeError, ValueError) as exc:
                logger.debug("parse mediainfo fmt duration failed: %s", exc)

    # 3) subtitle_streams / video_streams 显式字段
    sub_streams = raw.get("subtitle_streams")
    if isinstance(sub_streams, list):
        subtitle_count = max(subtitle_count, len(sub_streams))
    elif isinstance(sub_streams, int):
        subtitle_count = max(subtitle_count, sub_streams)

    vid_streams = raw.get("video_streams")
    if isinstance(vid_streams, list):
        for vs in vid_streams:
            if isinstance(vs, dict):
                if width is None:
                    width = _try_int_pos(vs.get("width") or vs.get("Width"))
                if height is None:
                    height = _try_int_pos(vs.get("height") or vs.get("Height"))
                if width and height:
                    break

    streams = raw.get("streams")
    if isinstance(streams, list):
        cnt = sum(1 for s in streams if isinstance(s, dict) and str(s.get("codec_type") or "").lower() == "subtitle")
        subtitle_count = max(subtitle_count, cnt)
        for s in streams:
            if isinstance(s, dict) and str(s.get("codec_type") or "").lower() == "video":
                if width is None:
                    width = _try_int_pos(s.get("width") or s.get("coded_width"))
                if height is None:
                    height = _try_int_pos(s.get("height") or s.get("coded_height"))
                if width and height:
                    break

    # 4) Emby / Jellyfin MediaSources
    media_sources = raw.get("MediaSources")
    if isinstance(media_sources, list) and media_sources and isinstance(media_sources[0], dict):
        ms0 = media_sources[0]
        if bit_rate is None and ms0.get("Bitrate") is not None:
            try:
                bit_rate = float(ms0["Bitrate"])
            except (TypeError, ValueError) as exc:
                logger.debug("parse mediainfo emby bitrate failed: %s", exc)
        if duration_s is None and ms0.get("RunTimeTicks") is not None:
            try:
                duration_s = float(ms0["RunTimeTicks"]) / 10_000_000.0
            except (TypeError, ValueError) as exc:
                logger.debug("parse mediainfo emby duration failed: %s", exc)
        m_streams = ms0.get("MediaStreams")
        if isinstance(m_streams, list):
            cnt = sum(1 for s in m_streams if isinstance(s, dict) and str(s.get("Type") or "").lower() == "subtitle")
            subtitle_count = max(subtitle_count, cnt)
            for s in m_streams:
                if isinstance(s, dict) and str(s.get("Type") or "").lower() == "video":
                    if width is None:
                        width = _try_int_pos(s.get("Width"))
                    if height is None:
                        height = _try_int_pos(s.get("Height"))
                    if width and height:
                        break

    # 5) MediaInfo CLI JSON: media.track
    media_obj = raw.get("media")
    if isinstance(media_obj, dict) and isinstance(media_obj.get("track"), list):
        tracks = [t for t in media_obj["track"] if isinstance(t, dict)]
        for t in tracks:
            t_type = str(t.get("@type") or "").lower()
            if t_type == "general":
                if bit_rate is None and t.get("OverallBitRate") is not None:
                    try:
                        bit_rate = float(t["OverallBitRate"])
                    except (TypeError, ValueError) as exc:
                        logger.debug("parse mediainfo cli bitrate failed: %s", exc)
                if duration_s is None and t.get("Duration") is not None:
                    try:
                        duration_s = float(t["Duration"])
                    except (TypeError, ValueError) as exc:
                        logger.debug("parse mediainfo cli duration failed: %s", exc)
            elif t_type == "video":
                if width is None:
                    width = _try_int_pos(t.get("Width"))
                if height is None:
                    height = _try_int_pos(t.get("Height"))
        cnt = sum(1 for t in tracks if str(t.get("@type") or "").lower() == "text")
        subtitle_count = max(subtitle_count, cnt)

    return {
        "bit_rate": bit_rate,
        "duration_s": duration_s,
        "subtitle_count": subtitle_count,
        "width": width,
        "height": height,
    }


_parse_mediainfo_file = parse_mediainfo_file


_index_local_strm_tree = index_local_strm_tree_scoped


def _escape_sql_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _list_cached_account_ids_btree(db: Session) -> list[int]:
    """按账号主键严格向前跳扫，不截断后面的账号。"""
    account_ids: list[int] = []
    last_aid = -1
    while True:
        next_aid = db.scalar(
            select(DriveAccountLsdirCache.account_id)
            .where(DriveAccountLsdirCache.account_id > last_aid)
            .order_by(DriveAccountLsdirCache.account_id.asc())
            .limit(1)
        )
        if next_aid is None or int(next_aid) <= last_aid:
            break
        last_aid = int(next_aid)
        account_ids.append(last_aid)
    return account_ids


def _collect_account_top_roots_btree(db: Session, account_id: int, *, max_jumps: int | None = None) -> set[str]:
    """用索引跳过整个子树。散文件在 SQL 中过滤，不占用目录数或往返次数。"""
    found: set[str] = set()
    cursor = "/"
    path = DriveAccountLsdirCache.full_path
    video_name = func.lower(DriveAccountLsdirCache.name)
    is_video = or_(*(video_name.like(f"%{ext}") for ext in sorted(_VIDEO_EXTS)))
    while max_jumps is None or len(found) < max_jumps:
        raw = db.scalar(
            select(path)
            .where(
                DriveAccountLsdirCache.account_id == account_id,
                DriveAccountLsdirCache.is_dir.is_(False),
                is_video,
                path > cursor,
                path < "0",
                path.like("/%/_%"),
            )
            .order_by(path.asc())
            .limit(1)
        )
        if not raw:
            break
        segment = raw[1:].split("/", 1)[0]
        if segment.strip() and segment.strip() not in {".", ".."}:
            found.add(f"/{segment}")
        # 子树 /A/… 后的下界为 /A0，/A-…、/A.… 已按索引顺序处理。
        next_cursor = f"/{segment}0"
        if next_cursor == cursor:
            break
        cursor = next_cursor
    return found


def _candidate_groups(db: Session, strm_root_override: str | None = None, limit: int = 30):
    config = dl302_strm.load_effective_strm_config(db, create_if_missing=False)
    base = Path(str(strm_root_override or config.get("strm_root_dir") or "/strm"))
    cached = {aid: _collect_account_top_roots_btree(db, aid) for aid in _list_cached_account_ids_btree(db)}
    return group_library_roots(db, config, base, cached, limit)


def _flat_roots(groups: dict[str, list[dict[str, str]]]) -> list[str]:
    return [item["path"] for group in groups.values() for item in group]


def list_library_health_candidate_roots(
    db: Session, *, strm_root_override: str | None = None, limit: int = 30,
) -> list[str]:
    return _flat_roots(_candidate_groups(db, strm_root_override, limit))


def _cache_scope_filters(scope: LibraryScope) -> list[Any]:
    cache = DriveAccountLsdirCache
    filters = []
    if scope.drive:
        match = cache.account_id.in_(scope.account_ids)
        if scope.drive_type:
            # 兼容仅有目录缓存的账号，已有账号以当前配置为准。
            match |= (cache.account_id.not_in(scope.names.keys()) & (cache.drive_type == scope.drive_type))
        filters.append(match)
    if scope.cloud_root != "/":
        prefix = _escape_sql_like(scope.cloud_root)
        filters.append((cache.full_path == scope.cloud_root) | cache.full_path.like(f"{prefix}/%", escape="\\"))
    return filters


def validate_library_health_root(
    db: Session,
    *,
    root: str,
    strm_root_override: str | None = None,
) -> int:
    """D-53: 校验媒体库健康扫描 root 目录是否在网盘目录缓存或本地 STRM 目录存在，防止不存在路径污染健康报告。"""
    try:
        norm_root = normalize_library_root(root)
    except ValueError as exc:
        raise not_found("LIBRARY_HEALTH_ROOT_NOT_FOUND", "请选择有效的媒体库目录") from exc
    config = dl302_strm.load_effective_strm_config(db, create_if_missing=False)
    scope = LibraryScope(db, config, norm_root)
    filters = _cache_scope_filters(scope)
    cache = DriveAccountLsdirCache
    stmt = select(func.count(cache.id)).where(cache.is_dir.is_(False), *filters)
    root_matched_rows = int(db.scalar(stmt) or 0)
    if norm_root == "/" or root_matched_rows:
        return root_matched_rows
    if db.scalar(select(cache.id).where(cache.is_dir.is_(True), *filters, cache.full_path == scope.cloud_root).limit(1)):
        return 0
    base = Path(str(strm_root_override or config.get("strm_root_dir") or "/strm"))
    if any(local_scope_path(base, sub).is_dir() for sub in scope.local_roots(base)):
        return 0
    if not scope.drive and norm_root[1:] in managed_media_roots(db):
        return 0

    candidates = list_library_health_candidate_roots(db, strm_root_override=strm_root_override, limit=12)
    cand_hint = f"；可用顶层目录：{', '.join(candidates)}" if candidates else ""
    raise not_found(
        "LIBRARY_HEALTH_ROOT_NOT_FOUND",
        f"扫描目录 {norm_root} 在网盘目录缓存与本地 STRM 目录中均不存在（root_matched_rows=0）{cand_hint}",
        detail=json.dumps({"available_roots": candidates}, ensure_ascii=False),
    )


@boost_sqlite_snapshot
def _load_library_snapshot(db: Session, *, root: str, strm_root_override: str | None = None) -> dict[str, Any]:
    """短只读事务快照：读取目录缓存与配置，随后立即可关闭 Session。"""
    global _LATEST_FULL_REPORT
    with _JOB_LOCK:
        if _LATEST_FULL_REPORT and sum(map(len, _LATEST_FULL_REPORT.get("items", {}).values())) > 5000:
            _LATEST_FULL_REPORT = None
    norm_root = normalize_library_root(root)
    config = dl302_strm.load_effective_strm_config(db, create_if_missing=False)
    strm_root_dir = str(strm_root_override or config.get("strm_root_dir") or "/strm")

    scope = LibraryScope(db, config, norm_root)
    base_where = [DriveAccountLsdirCache.is_dir.is_(False), *_cache_scope_filters(scope)]
    prefixes: dict[int, tuple[str, ...]] = {}
    # 主键游标分页和列投影，避免加载全表 ORM 对象。
    entries: list[dict[str, Any]] = []
    last_id = 0
    batch_size = 5000
    while True:
        batch = db.execute(
            select(
                DriveAccountLsdirCache.id,
                DriveAccountLsdirCache.account_id,
                DriveAccountLsdirCache.drive_type,
                DriveAccountLsdirCache.full_path,
                DriveAccountLsdirCache.name,
                DriveAccountLsdirCache.size,
            )
            .where(*base_where, DriveAccountLsdirCache.id > last_id)
            .order_by(DriveAccountLsdirCache.id.asc())
            .limit(batch_size)
        ).all()
        if not batch:
            break
        for row_id, acc_id_val, drive_type, raw_fp, raw_name, raw_size in batch:
            acc_int = int(acc_id_val)
            fp_str = _norm_posix(str(raw_fp or ""))
            # SQLite LIKE 和部分 MySQL 排序规则忽略大小写，重扫必须与本地目录边界一致。
            if scope.cloud_root != "/" and fp_str != scope.cloud_root and not fp_str.startswith(scope.cloud_root + "/"):
                continue
            if acc_int not in prefixes:
                prefixes[acc_int] = scope.prefixes_for(acc_int, drive_type)
            entries.append(
                {
                    "account_id": acc_int,
                    "account_name": scope.names.get(acc_int, f"account-{acc_int}"),
                    "local_prefixes": prefixes[acc_int],
                    "full_path": fp_str,
                    "name": str(raw_name or posixpath.basename(fp_str)),
                    "size": int(raw_size) if raw_size is not None else None,
                }
            )
        last_id = int(batch[-1][0])
        if len(batch) < batch_size:
            break
    entries.sort(key=lambda item: item["full_path"])
    return {
        "root": norm_root,
        "strm_root_dir": strm_root_dir,
        "root_matched_rows": len(entries),
        "local_roots": scope.local_roots(Path(strm_root_dir)),
        "known_accounts": sorted(scope.account_dirs),
        "entries": entries,
    }


def _collect_duplicate_items(videos: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """检测同一「作品+季+集」重复或同体积高相似度重复视频。"""
    ep_groups: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
    size_groups: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for v in videos:
        work_dir = _work_dir_of(v["full_path"])
        work_key = posixpath.basename(work_dir).lower() or work_dir.lower()
        sig = library_episode_dedup.extract_episode_signature(v["name"])
        if sig.get("episode") is not None:
            gkey = ("ep", work_key, int(sig.get("season") or 1), int(sig["episode"]), sig.get("part") or "", sig.get("version") or "")
            ep_groups[gkey].append(v)
        elif sig.get("period"):
            gkey = ("period", work_key, str(sig["period"]), sig.get("part") or "", sig.get("version") or "")
            ep_groups[gkey].append(v)
        sz = v.get("size")
        if sz is not None and int(sz) > 0:
            size_groups[int(sz)].append(v)

    dup_items: list[dict[str, Any]] = []
    dup_seen_paths: set[str] = set()
    for _gkey, members in ep_groups.items():
        if len(members) < 2:
            continue
        paths = [m["full_path"] for m in members]
        for m in members:
            fp = m["full_path"]
            if fp in dup_seen_paths:
                continue
            dup_seen_paths.add(fp)
            dup_items.append(
                {
                    "path": fp,
                    "account_name": m.get("account_name") or "",
                    "size": m.get("size"),
                    "severity": "severe",
                    "reason": f"同作品同季集重复（共 {len(members)} 份）",
                    "peers": [p for p in paths if p != fp][:5],
                }
            )
    for sz, members in size_groups.items():
        if len(members) < 2:
            continue
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                a, b = members[i], members[j]
                sa = posixpath.splitext(a["name"])[0].lower()
                sb = posixpath.splitext(b["name"])[0].lower()
                ratio = SequenceMatcher(None, sa, sb).ratio()
                if ratio >= 0.9:
                    for item, peer in ((a, b), (b, a)):
                        fp = item["full_path"]
                        if fp in dup_seen_paths:
                            continue
                        dup_seen_paths.add(fp)
                        dup_items.append(
                            {
                                "path": fp,
                                "account_name": item.get("account_name") or "",
                                "size": sz,
                                "severity": "severe",
                                "reason": f"同体积且文件名高度相似（相似度 {ratio:.2f}）",
                                "peers": [peer["full_path"]],
                            }
                        )
    return dup_items


def _evaluate_library_snapshot(
    snapshot: dict[str, Any],
    *,
    limits: dict[str, int] | None = None,
    sample_limit: int = 50,
    progress_cb: Callable[[str, str], None] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """纯内存 + 只读文件系统五类健康分析，返回 (summary_report, full_report)。"""
    started = time.monotonic()
    norm_root = str(snapshot["root"])
    strm_root = Path(str(snapshot["strm_root_dir"])).resolve()
    entries: list[dict[str, Any]] = list(snapshot["entries"])

    if progress_cb:
        progress_cb("index_local", "扫描本地 STRM 与 mediainfo 索引")
    local_idx = index_local_strm_tree_scoped(strm_root, root=norm_root, roots=snapshot.get("local_roots"))
    local_dir_files: dict[str, set[str]] = local_idx["local_dir_files"]
    local_work_posters: set[str] = local_idx["local_work_posters"]
    known_accounts = {str(a).strip().lower() for a in (snapshot.get("known_accounts") or ()) if str(a).strip()}

    thresholds = _load_bitrate_thresholds()
    file_ignore_rules, env_ignore_rules = _load_ignore_rules(strm_root, norm_root)

    # 建立网盘缓存按目录的文件索引（用于无字幕 / 无封面判定）；命中忽略清单的文件直接跳过，不参与任何分类也不计数
    cloud_dir_files: dict[str, set[str]] = defaultdict(set)
    videos: list[dict[str, Any]] = []
    ignored_count = 0
    for e in entries:
        fp = e["full_path"]
        name = e["name"]
        parent = posixpath.dirname(fp)
        cloud_dir_files[parent.lower()].add(name.lower())
        ext = posixpath.splitext(name)[1].lower()
        if ext in _VIDEO_EXTS:
            if _is_ignored_path(fp, norm_root, file_ignore_rules, env_ignore_rules):
                ignored_count += 1
                continue
            videos.append(e)

    # 其他目录或其他网盘有缓存，不代表当前目录已有缓存。
    if not snapshot.get("root_matched_rows") and not entries:
        for item in local_idx["local_strm_items"]:
            if _is_ignored_path(item["full_path"], norm_root, file_ignore_rules, env_ignore_rules):
                ignored_count += 1
                continue
            videos.append(item)

    # 1) 重复检测：同一「作品+季+集」>=2 个文件，或 size 相同(>0) 且文件名相似度 >= 0.9
    if progress_cb:
        progress_cb("check_duplicate", f"检查重复文件（{len(videos)} 视频）")
    dup_items = _collect_duplicate_items(videos)

    # 2) 低码率 / 质量未知 / 3) 无字幕 / 5) 命名不规范（单遍扫描）
    if progress_cb:
        progress_cb("check_quality", f"检查低码率 / 无字幕 / 命名规范（{len(videos)} 视频）")
    entry_dirs_by_stem, sidecar_dirs_by_stem = build_stem_uniqueness_sets(videos, local_idx)
    low_bitrate_items: list[dict[str, Any]] = []
    quality_unknown_items: list[dict[str, Any]] = []
    no_subtitle_items: list[dict[str, Any]] = []
    unknown_subtitle_items: list[dict[str, Any]] = []
    bad_naming_items: list[dict[str, Any]] = []
    works_seen: dict[str, dict[str, Any]] = {}

    for v in videos:
        fp = v["full_path"]
        name = v["name"]
        stem = posixpath.splitext(name)[0]
        stem_low = stem.lower()
        parent_low = posixpath.dirname(fp).lower()
        work_dir = _work_dir_of(fp)
        if work_dir not in works_seen:
            works_seen[work_dir] = {"work_dir": work_dir, "account_name": v.get("account_name") or "",
                                    "local_dirs": local_candidate_dirs(v, work_dir)}

        media_kind = _classify_media_kind(fp, name)
        mi_path = resolve_mediainfo_path(
            v,
            local_idx,
            norm_root=norm_root,
            known_accounts=known_accounts,
            entry_dirs_by_stem=entry_dirs_by_stem,
            sidecar_dirs_by_stem=sidecar_dirs_by_stem,
        )
        mi = _parse_mediainfo_file(mi_path) if mi_path is not None else None
        sz = v.get("size")

        width = mi.get("width") if isinstance(mi, dict) else None
        height = mi.get("height") if isinstance(mi, dict) else None
        resolution_tier = _resolve_resolution_tier(height)
        threshold_mbps = _threshold_mbps_for(media_kind, resolution_tier, thresholds)
        threshold_bps = threshold_mbps * 1_000_000.0

        # 2) 低码率（D-12 方案 B：仅 mediainfo 证实进 low_bitrate；无 mediainfo 进 quality_unknown）
        if mi is not None and mi.get("bit_rate") is not None and float(mi["bit_rate"]) > 0:
            br = float(mi["bit_rate"])
            dur = mi.get("duration_s")
            consistent = True
            if sz is not None and int(sz) > 0 and dur is not None and float(dur) > 60:
                calc_br = (float(sz) * 8.0) / float(dur)
                consistent = calc_br < (threshold_bps * 1.15)
            if br < threshold_bps and consistent:
                br_mbps = round(br / 1_000_000.0, 2)
                sev = "severe" if br < (threshold_bps * 0.5) else "info"
                tier_tag = f"{resolution_tier.upper()}" + (f"/{height}p" if height else "")
                low_bitrate_items.append(
                    {
                        "path": fp,
                        "account_name": v.get("account_name") or "",
                        "size": sz,
                        "media_kind": media_kind,
                        "resolution_tier": resolution_tier,
                        "width": width,
                        "height": height,
                        "bitrate_mbps": br_mbps,
                        "threshold_mbps": round(threshold_mbps, 1),
                        "estimated": False,
                        "severity": sev,
                        "detail": f"[{tier_tag}] 码率 {br_mbps:.2f} Mbps < 阈值 {threshold_mbps:g} Mbps（{'严重低于半档' if sev == 'severe' else '轻度偏低'}）",
                    }
                )
        else:
            est_detail = "缺少 mediainfo 或码率字段，无法核验真实码率"
            estimated_flag = False
            if sz is not None and int(sz) > 0:
                est_hours = 1.8 if media_kind == "movie" else 0.75
                gb_per_hour = (float(sz) / _BYTES_PER_GB) / est_hours
                if gb_per_hour < _EST_GB_PER_HOUR_THRESHOLD:
                    estimated_flag = True
                    est_detail = f"缺少 mediainfo，按体积粗估约 {gb_per_hour:.2f} GB/h < 1.2 GB/h（补齐 mediainfo 后再核验）"
            quality_unknown_items.append(
                {
                    "path": fp,
                    "account_name": v.get("account_name") or "",
                    "size": sz,
                    "media_kind": media_kind,
                    "resolution_tier": "unknown",
                    "bitrate_mbps": None,
                    "threshold_mbps": round(threshold_mbps, 1),
                    "estimated": estimated_flag,
                    "severity": "info",
                    "detail": est_detail,
                }
            )

        # 3) 无字幕 / 字幕未知（F-090 + D-12：确认无字幕轨 = severe；缺 mediainfo = info）
        has_ext_sub = False
        sibling_names = set(cloud_dir_files.get(parent_low, set()))
        for candidate_dir in local_candidate_dirs(v, parent_low):
            sibling_names |= local_dir_files.get(candidate_dir, set())
        for sib in sibling_names:
            ext_s = posixpath.splitext(sib)[1].lower()
            if ext_s in _SUBTITLE_EXTS and (sib.startswith(f"{stem_low}.") or posixpath.splitext(sib)[0] == stem_low):
                has_ext_sub = True
                break
        if not has_ext_sub:
            if mi is None:
                unknown_subtitle_items.append(
                    {
                        "path": fp,
                        "account_name": v.get("account_name") or "",
                        "size": sz,
                        "mediainfo_checked": False,
                        "severity": "info",
                        "detail": "同目录无同名外挂字幕且缺少 mediainfo，无法判断是否含内嵌字幕",
                    }
                )
            elif int(mi.get("subtitle_count") or 0) <= 0:
                no_subtitle_items.append(
                    {
                        "path": fp,
                        "account_name": v.get("account_name") or "",
                        "size": sz,
                        "mediainfo_checked": True,
                        "severity": "severe",
                        "detail": "同目录无同名 .srt/.ass/.ssa 且 mediainfo 确认无内嵌字幕轨",
                    }
                )

        # 5) 命名不规范（覆盖括号年份、百集番剧与全部视频封装）
        if not v.get("from_strm"):
            naming_ok = is_valid_video_naming(name, media_kind, full_path=fp)
            if not naming_ok:
                expected_hint = "需符合 *.SxxExx*.<视频后缀>" if media_kind == "tv" else "需符合 片名 (YYYY) 或 *.YYYY.<视频后缀>"
                bad_naming_items.append(
                    {
                        "path": fp,
                        "account_name": v.get("account_name") or "",
                        "size": sz,
                        "media_kind": media_kind,
                        "severity": "severe",
                        "detail": f"命名不规范（{expected_hint}）",
                    }
                )

    # 4) 无封面（按作品目录检查）
    if progress_cb:
        progress_cb("check_poster", f"检查作品封面（{len(works_seen)} 部作品）")
    no_poster_items: list[dict[str, Any]] = []
    for work_dir, meta in sorted(works_seen.items()):
        w_low = work_dir.lower()
        w_base_low = posixpath.basename(work_dir).lower()
        cloud_files = cloud_dir_files.get(w_low, set())
        has_cloud_poster = any(
            fn in _POSTER_EXACT_NAMES or (w_base_low and fn == f"{w_base_low}.jpg")
            for fn in cloud_files
        )
        has_local_poster = any(path in local_work_posters for path in meta["local_dirs"])
        if not has_cloud_poster and not has_local_poster:
            no_poster_items.append(
                {
                    "path": work_dir,
                    "account_name": meta.get("account_name") or "",
                    "size": None,
                    "severity": "severe",
                    "detail": "作品目录缺少 poster.jpg / folder.jpg / fanart.jpg / <作品名>.jpg",
                }
            )

    duration_ms = int(round((time.monotonic() - started) * 1000))
    now_iso = datetime.now(timezone.utc).isoformat()
    lim_map = dict(limits or {})
    default_lim = max(10, min(500, int(sample_limit or 50)))

    def _cap(cat: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        n = max(1, min(1000, int(lim_map.get(cat, default_lim))))
        return rows[:n]

    full_items = {
        "duplicate": dup_items,
        "low_bitrate": low_bitrate_items,
        "quality_unknown": quality_unknown_items,
        "no_subtitle": no_subtitle_items,
        "unknown_subtitle": unknown_subtitle_items,
        "no_poster": no_poster_items,
        "bad_naming": bad_naming_items,
    }
    counts = {k: len(full_items[k]) for k in _ALL_CATEGORIES}
    severe_counts = {
        k: sum(1 for it in full_items[k] if it.get("severity") == "severe")
        for k in _ALL_CATEGORIES
    }
    info_counts = {
        k: sum(1 for it in full_items[k] if it.get("severity") != "severe")
        for k in _ALL_CATEGORIES
    }
    severe_total = sum(severe_counts.values())
    missing_mediainfo_paths = {
        str(it.get("path") or "")
        for it in (*quality_unknown_items, *unknown_subtitle_items)
        if it.get("path")
    }
    missing_mediainfo_videos = len(missing_mediainfo_paths)
    info_paths = {
        str(it.get("path") or "")
        for cat in _ALL_CATEGORIES
        for it in full_items[cat]
        if it.get("severity") != "severe" and it.get("path")
    }
    info_total = len(info_paths)
    samples = {k: _cap(k, v) for k, v in full_items.items()}

    summary_report = {
        "ok": True,
        "generated_at": now_iso,
        "root": norm_root,
        "root_matched_rows": int(snapshot.get("root_matched_rows") or 0),
        "strm_root_dir": str(strm_root),
        "total_videos": len(videos),
        "total_works": len(works_seen),
        "ignored_count": ignored_count,
        "duration_ms": duration_ms,
        "thresholds": thresholds,
        "ignore_globs": {
            "file": file_ignore_rules,
            "env": env_ignore_rules,
        },
        "counts": counts,
        "severe_counts": severe_counts,
        "info_counts": info_counts,
        "severe_total": severe_total,
        "info_total": info_total,
        "missing_mediainfo_videos": missing_mediainfo_videos,
        "samples": samples,
    }
    full_report = {
        **summary_report,
        "items": full_items,
    }
    return summary_report, full_report


@release_after_scan
def scan_library_health(
    db: Session,
    *,
    root: str = "/",
    limits: dict[str, int] | None = None,
    sample_limit: int = 50,
    progress_cb: Callable[[str, str], None] | None = None,
    strm_root_override: str | None = None,
) -> dict[str, Any]:
    """同步执行一次只读媒体库健康扫描（不修改任何业务数据）。"""
    global _LATEST_FULL_REPORT
    snapshot = _load_library_snapshot(db, root=root, strm_root_override=strm_root_override)
    summary_report, full_report = _evaluate_library_snapshot(
        snapshot, limits=limits, sample_limit=sample_limit, progress_cb=progress_cb)
    with _JOB_LOCK:
        _LATEST_FULL_REPORT = full_report
    return summary_report


def _build_weekly_notify_text(report: dict[str, Any]) -> tuple[str, str]:
    now_sh = datetime.now(ZoneInfo("Asia/Shanghai"))
    iso_week = now_sh.isocalendar()[1]
    title = f"媒体库健康周报 W{iso_week:02d}"
    counts = report.get("counts") or {}
    severe_total = int(report.get("severe_total") or 0)
    info_total = int(report.get("info_total") or 0)
    samples = report.get("samples") or {}
    unk_sub = int(counts.get("unknown_subtitle", 0) or 0)
    qual_unk = int(counts.get("quality_unknown", 0) or 0)
    missing_cnt = int(
        report["missing_mediainfo_videos"]
        if isinstance(report.get("missing_mediainfo_videos"), int) and not isinstance(report.get("missing_mediainfo_videos"), bool)
        else max(unk_sub, qual_unk)
    )
    lines = [
        f"扫描目录：{report.get('root') or '/'}（视频 {report.get('total_videos', 0)} 个 / 作品 {report.get('total_works', 0)} 部 / 忽略 {report.get('ignored_count', 0)} 个）",
        f"汇总：需处理 {severe_total} 项 / 仅提示 {info_total} 项（按视频路径去重）",
        f"- 重复文件：{counts.get('duplicate', 0)}",
        f"- 低码率：{counts.get('low_bitrate', 0)}",
        f"- 质量未知（缺 mediainfo）：{qual_unk}",
        f"- 无字幕：{counts.get('no_subtitle', 0)}",
        f"- 字幕未知（缺 mediainfo）：{unk_sub}",
        f"- 无封面：{counts.get('no_poster', 0)}",
        f"- 命名不规范：{counts.get('bad_naming', 0)}",
    ]
    if missing_cnt > 0:
        lines.append(f"提示：共 {missing_cnt} 个视频暂缺 MediaInfo（可一键从 Emby 同步补齐后再核验码率与内嵌字幕）。")
    labels = [
        ("duplicate", "重复样本"),
        ("low_bitrate", "低码率样本"),
        ("quality_unknown", "质量未知样本"),
        ("no_subtitle", "无字幕样本"),
        ("unknown_subtitle", "字幕未知样本"),
        ("no_poster", "无封面样本"),
        ("bad_naming", "命名不规范样本"),
    ]
    for key, label in labels:
        rows = (samples.get(key) or [])[:3]
        if rows:
            lines.append(f"\n[{label} 前 {len(rows)} 条]")
            for r in rows:
                lines.append(f"  · {r.get('path') or ''}")
    return title, "\n".join(lines)


@release_after_scan
def run_library_health_job(
    *,
    root: str = "/",
    trigger: str = "manual",
    action: str = "manual",
    send_notify: bool = False,
    job_id: str | None = None,
) -> dict[str, Any]:
    """在独立心跳与重任务槽位下执行库健康扫描，写 operation_logs 并按需发通知。"""
    global _LATEST_FULL_REPORT
    jid = str(job_id or uuid.uuid4().hex[:12])
    with task_heartbeat.start_task(
        f"library_health:{jid}",
        kind="library_health",
        module="library_health",
        action=action,
        name="媒体库健康周报扫描",
        stage="snapshot",
        progress="读取媒体库快照",
        timeout_seconds=1200.0,
    ) as hb:
        with task_heartbeat.heavy_write_slot("library_health", action, name="媒体库健康扫描"):
            # 短只读事务：立刻读取快照并释放数据库连接，避免持锁
            with SessionLocal() as rdb:
                snapshot = _load_library_snapshot(rdb, root=root)

            # 纯只读内存 + 本地文件系统分析（零数据库连接持有）
            summary_report, full_report = _evaluate_library_snapshot(
                snapshot,
                sample_limit=50,
                progress_cb=lambda stage, prog: hb.beat(stage, progress=prog),
            )
            with _JOB_LOCK:
                _LATEST_FULL_REPORT = full_report

            counts = summary_report["counts"]
            severe_total = int(summary_report.get("severe_total") or 0)
            info_total = int(summary_report.get("info_total") or 0)
            summary_text = (
                f"库健康扫描完成（视频 {summary_report['total_videos']} / 作品 {summary_report['total_works']}）："
                f"需处理 {severe_total} 项 / 仅提示 {info_total} 项（内容本身如此）；"
                f"重复 {counts['duplicate']}、低码率 {counts['low_bitrate']}、"
                f"质量未知 {counts.get('quality_unknown', 0)}、"
                f"无字幕 {counts['no_subtitle']}、字幕未知 {counts.get('unknown_subtitle', 0)}、"
                f"无封面 {counts['no_poster']}、命名不规范 {counts['bad_naming']}"
            )

            # 短写事务落库 1 条 operation_logs
            hb.beat("persist", progress=f"写入报告（需处理 {severe_total} / 仅提示 {info_total}）")
            with SessionLocal() as wdb:
                operation_logs.write_operation_log(
                    wdb,
                    module="library_health",
                    action=action,
                    status="success",
                    trigger=trigger,
                    target_type="library_health",
                    target_id=jid,
                    target_name=f"媒体库健康扫描（{summary_report['root']}）",
                    summary=summary_text,
                    detail=summary_report,
                    duration_ms=int(summary_report.get("duration_ms") or 0),
                )
                wdb.commit()

            # 通知发送在独立短会话中执行，渠道未配或发送失败仅记 warning，绝不影响任务成功
            if send_notify:
                hb.beat("notify", progress="发送健康周报通知")
                title, content = _build_weekly_notify_text(summary_report)
                try:
                    with SessionLocal() as ndb:
                        results = send_runtime(
                            ndb,
                            title,
                            content,
                            event_key="library_health_weekly",
                            ctx={
                                "task_name": title,
                                "count": severe_total,
                                "status": "success",
                                "reason": content,
                            },
                            bypass_dedup=True,
                            bypass_quiet_hours=True,
                        )
                        ndb.commit()
                        if not results:
                            logger.warning("媒体库健康周报未配置通知渠道，已跳过推送（任务仍标记成功）")
                        elif not any(isinstance(r, dict) and r.get("ok") for r in results):
                            logger.warning("媒体库健康周报通知渠道发送失败，已记录告警（任务仍标记成功）：%s", results)
                except Exception as exc:
                    logger.warning("媒体库健康周报通知发送异常（任务仍标记成功）: %s", exc)

            return summary_report


def _update_job(job_id: str, **patch: Any) -> None:
    with _JOB_LOCK:
        cur = _JOBS.get(job_id)
        if cur is not None:
            cur.update(patch)


def _health_scan_worker(job_id: str, root: str, send_notify: bool) -> None:
    _update_job(job_id, status="running", started_at=datetime.now(timezone.utc).isoformat())
    try:
        report = run_library_health_job(
            root=root,
            trigger="manual",
            action="manual",
            send_notify=send_notify,
            job_id=job_id,
        )
        _update_job(
            job_id,
            status="completed",
            finished_at=datetime.now(timezone.utc).isoformat(),
            report=report,
            error=None,
        )
    except Exception as exc:
        logger.warning("F-072 库健康扫描失败 job_id=%s err=%s", job_id, exc, exc_info=True)
        try:
            with SessionLocal() as edb:
                operation_logs.write_operation_log(
                    edb,
                    module="library_health",
                    action="manual",
                    status="failed",
                    trigger="manual",
                    target_type="library_health",
                    target_id=job_id,
                    target_name=f"媒体库健康扫描（{root}）",
                    summary=f"库健康扫描失败：{exc}",
                    error_message=str(exc),
                )
                edb.commit()
        except Exception as log_exc:
            logger.debug("write failed library_health operation log failed: %s", log_exc)
        _update_job(
            job_id,
            status="failed",
            finished_at=datetime.now(timezone.utc).isoformat(),
            error=str(exc),
        )


def start_library_health_scan_job(*, root: str = "/", send_notify: bool = False) -> dict[str, Any]:
    """启动异步库健康扫描，供 POST /api/library-health/scan 立即 202 返回。"""
    job_id = uuid.uuid4().hex[:16]
    norm_root = _norm_posix(root)
    job_info: dict[str, Any] = {
        "ok": True,
        "job_id": job_id,
        "status": "queued",
        "root": norm_root,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "started_at": None,
        "finished_at": None,
        "error": None,
        "report": None,
    }
    with _JOB_LOCK:
        if len(_JOB_ORDER) == _JOB_ORDER.maxlen:
            old_id = _JOB_ORDER.popleft()
            _JOBS.pop(old_id, None)
        _JOB_ORDER.append(job_id)
        _JOBS[job_id] = job_info

    from app.services.background_jobs import background_job_manager

    background_job_manager.submit(
        "library_health",
        lambda _ctx: _health_scan_worker(job_id, norm_root, bool(send_notify)),
        name=f"媒体库健康扫描:{norm_root}",
        max_concurrency=1,
        job_id=job_id,
    )
    return {
        "ok": True,
        "job_id": job_id,
        "status": "queued",
        "message": "已启动媒体库健康后台扫描，请稍后刷新查看最新报告",
    }


def get_library_health_job(job_id: str) -> dict[str, Any] | None:
    with _JOB_LOCK:
        row = _JOBS.get(str(job_id or "").strip())
        return dict(row) if row is not None else None


def get_latest_library_health_report(db: Session, *, trend_limit: int = 8) -> dict[str, Any]:
    """从 operation_logs(module='library_health') 读取最近一次报告与最近 8 次趋势。"""
    rows = list(
        db.scalars(
            select(OperationLog)
            .options(noload(OperationLog.entries))
            .where(OperationLog.module == "library_health", OperationLog.status == "success")
            .order_by(OperationLog.id.desc())
            .limit(max(1, min(30, int(trend_limit or 8))))
        ).all()
    )
    trend: list[dict[str, Any]] = []
    latest_report: dict[str, Any] | None = None

    for idx, row in enumerate(rows):
        parsed: dict[str, Any] = {}
        if row.detail_json:
            try:
                obj = json.loads(row.detail_json)
                if isinstance(obj, dict):
                    parsed = obj
            except Exception as parse_exc:
                logger.debug("parse library_health detail_json failed log_id=%s err=%s", row.id, parse_exc)
                parsed = {}
        raw_counts = parsed.get("counts") if isinstance(parsed.get("counts"), dict) else {}
        counts = {
            "duplicate": int(raw_counts.get("duplicate") or 0),
            "low_bitrate": int(raw_counts.get("low_bitrate") or 0),
            "quality_unknown": int(raw_counts.get("quality_unknown") or 0),
            "no_subtitle": int(raw_counts.get("no_subtitle") or 0),
            "unknown_subtitle": int(raw_counts.get("unknown_subtitle") or 0),
            "no_poster": int(raw_counts.get("no_poster") or 0),
            "bad_naming": int(raw_counts.get("bad_naming") or 0),
        }
        raw_severe = parsed.get("severe_counts") if isinstance(parsed.get("severe_counts"), dict) else None
        raw_info = parsed.get("info_counts") if isinstance(parsed.get("info_counts"), dict) else None
        severe_counts = (
            {k: int(raw_severe.get(k) or 0) for k in _ALL_CATEGORIES}
            if raw_severe is not None
            else {k: (0 if k in ("unknown_subtitle", "quality_unknown") else counts[k]) for k in _ALL_CATEGORIES}
        )
        info_counts = (
            {k: int(raw_info.get(k) or 0) for k in _ALL_CATEGORIES}
            if raw_info is not None
            else {k: (counts[k] if k in ("unknown_subtitle", "quality_unknown") else 0) for k in _ALL_CATEGORIES}
        )
        raw_info_total = parsed.get("info_total")
        if isinstance(raw_info_total, int) and not isinstance(raw_info_total, bool):
            dedup_info_total = raw_info_total
        else:
            legacy_missing = max(info_counts.get("quality_unknown", 0), info_counts.get("unknown_subtitle", 0))
            legacy_other = sum(
                v for k, v in info_counts.items() if k not in ("quality_unknown", "unknown_subtitle")
            )
            dedup_info_total = legacy_missing + legacy_other
        raw_missing_mi = parsed.get("missing_mediainfo_videos")
        missing_mi_val = (
            raw_missing_mi
            if isinstance(raw_missing_mi, int) and not isinstance(raw_missing_mi, bool)
            else max(counts.get("quality_unknown", 0), counts.get("unknown_subtitle", 0))
        )
        scanned_at = parsed.get("generated_at") or (row.finished_at.isoformat() if row.finished_at else (row.started_at.isoformat() if row.started_at else None))
        trend.append(
            {
                "log_id": int(row.id),
                "action": str(row.action or ""),
                "scanned_at": scanned_at,
                "total_videos": int(parsed.get("total_videos") or 0),
                "total_works": int(parsed.get("total_works") or 0),
                "counts": counts,
                "severe_counts": severe_counts,
                "severe_total": sum(severe_counts.values()),
                "info_total": dedup_info_total,
            }
        )
        if idx == 0:
            raw_samples = parsed.get("samples") if isinstance(parsed.get("samples"), dict) else {}
            latest_report = {
                "log_id": int(row.id),
                "action": str(row.action or ""),
                "scanned_at": scanned_at,
                "root": str(parsed.get("root") or "/"),
                "total_videos": int(parsed.get("total_videos") or 0),
                "total_works": int(parsed.get("total_works") or 0),
                "ignored_count": int(parsed.get("ignored_count") or 0),
                "duration_ms": int(parsed.get("duration_ms") or row.duration_ms or 0),
                "summary": row.summary,
                "counts": counts,
                "severe_counts": severe_counts,
                "info_counts": info_counts,
                "severe_total": sum(severe_counts.values()),
                "info_total": dedup_info_total,
                "missing_mediainfo_videos": missing_mi_val,
                "samples": {k: (raw_samples.get(k) or []) for k in _ALL_CATEGORIES},
            }

    # 检查当前是否有运行中的库健康扫描任务，并返回活跃 job_id 以便前端初载续接轮询
    active_snap = task_heartbeat.snapshot_active_tasks()
    running_hb = any(str(t.get("module") or "") == "library_health" for t in active_snap.get("tasks") or [])
    active_job_id: str | None = None
    with _JOB_LOCK:
        for jid in reversed(_JOB_ORDER):
            info = _JOBS.get(jid)
            if isinstance(info, dict) and str(info.get("status") or "") in ("queued", "running"):
                active_job_id = jid
                break
    running = bool(running_hb or active_job_id)
    groups = _candidate_groups(db)
    from app.services.mediainfo_sync_jobs import active_mediainfo_job_id

    return {
        "ok": True,
        "has_report": latest_report is not None,
        "running": running,
        "job_id": active_job_id,
        "active_mediainfo_job_id": active_mediainfo_job_id(),
        "available_roots": _flat_roots(groups),
        "root_groups": groups,
        "latest": latest_report,
        "trend": list(reversed(trend)),
    }


def reset_library_health_state_for_tests() -> None:
    """清空进程内健康报告缓存与任务状态（供测试隔离调用）。"""
    global _LATEST_FULL_REPORT
    with _JOB_LOCK:
        _LATEST_FULL_REPORT = None
        _JOBS.clear()
        _JOB_ORDER.clear()


def _format_library_health_csv(items_map: dict[str, Any]) -> str:
    def _safe_csv_cell(val: Any) -> str:
        s = str(val if val is not None else "")
        if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
            return "'" + s
        return s

    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf)
    writer.writerow(["category", "account_name", "path", "size", "detail"])
    for cat in _ALL_CATEGORIES:
        for item in items_map.get(cat) or []:
            if not isinstance(item, dict):
                continue
            detail = item.get("detail") or item.get("reason") or ""
            writer.writerow([
                _safe_csv_cell(cat),
                _safe_csv_cell(item.get("account_name") or ""),
                _safe_csv_cell(item.get("path") or ""),
                "" if item.get("size") is None else str(item.get("size")),
                _safe_csv_cell(detail),
            ])
    return buf.getvalue()


def export_library_health_csv_short_session(
    *,
    root: str = "/",
    strm_root_override: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """短只读会话导出全量媒体库健康明细：校验 root、校验缓存 root 匹配、失配时事务外全量重算且零写 OperationLog。"""
    norm_root = _norm_posix(root)
    with session_scope(auto_commit=False) as db:
        validate_library_health_root(db, root=norm_root, strm_root_override=strm_root_override)

    with _JOB_LOCK:
        cached = dict(_LATEST_FULL_REPORT) if _LATEST_FULL_REPORT is not None else None

    if (
        cached is not None
        and isinstance(cached.get("items"), dict)
        and str(cached.get("root") or "") == norm_root
    ):
        items_map = cached["items"]
        report_meta = cached
    else:
        with session_scope(auto_commit=False) as db:
            snapshot = _load_library_snapshot(db, root=norm_root, strm_root_override=strm_root_override)
        _, full = _evaluate_library_snapshot(snapshot, sample_limit=500)
        items_map = full["items"]
        report_meta = full

    return _format_library_health_csv(items_map), report_meta


def export_library_health_csv(
    db: Session,
    *,
    root: str = "/",
    strm_root_override: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """导出全量媒体库健康明细 CSV（兼容已有 Session 入参，强制 root 校验与缓存 root 一致性检查）。"""
    norm_root = _norm_posix(root)
    validate_library_health_root(db, root=norm_root, strm_root_override=strm_root_override)

    with _JOB_LOCK:
        cached = dict(_LATEST_FULL_REPORT) if _LATEST_FULL_REPORT is not None else None

    if (
        cached is not None
        and isinstance(cached.get("items"), dict)
        and str(cached.get("root") or "") == norm_root
    ):
        items_map = cached["items"]
        report_meta = cached
    else:
        snapshot = _load_library_snapshot(db, root=norm_root, strm_root_override=strm_root_override)
        _, full = _evaluate_library_snapshot(snapshot, sample_limit=500)
        items_map = full["items"]
        report_meta = full

    return _format_library_health_csv(items_map), report_meta
