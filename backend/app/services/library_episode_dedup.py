"""F-078: 追剧/订阅任务按「作品 + 季/集/期号」对比目标媒体库判重，以及 only_after_episode 增量守卫。

解决核心痛点：
- 媒体库已入库并重命名后的文件（如 `后会友期.S01E01.mp4`），与分享链接里的原始文件名（如 `2026.10.22_第1期_4K.mp4`）不同名，
  传统基于文件名的判重会重复转存全套几十集（上百 GB）。
- 本模块从目标网盘的 `drive_account_lsdir_cache` 与 `monitor_file_records` 收集该作品已入库的季/集/期号签名，
  在转存计划生成前跳过已存在集数，同时保留综艺多版本（沉浸版/加更版/抢鲜版/上/下）区分，避免误跳过不同版本。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
import os
import posixpath
import re
from pathlib import Path
from typing import Any, Iterable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.monitor_file_record import MonitorFileRecord
from app.models.monitor_source import MonitorSource
from app.services.monitor_organize import identify

logger = logging.getLogger(__name__)

_VIDEO_EXTS = {
    ".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".mov", ".wmv", ".flv",
    ".rmvb", ".rm", ".webm", ".mpg", ".mpeg", ".iso", ".m4v", ".strm",
    ".3g2", ".3gp", ".asf", ".f4v", ".mts", ".ogv", ".vob",
}

_SUBTITLE_EXTS = {
    ".srt", ".ass", ".ssa", ".sub", ".idx", ".vtt", ".sup", ".smi", ".lrc",
}

_MEDIA_WHITELIST_EXTS = _VIDEO_EXTS | _SUBTITLE_EXTS

_ARCHIVE_EXTS = {
    ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz",
}

_NON_ARCHIVE_JUNK_EXTS = {
    ".part", ".tmp", ".td", ".!qb", ".!ut", ".aria2",
    ".torrent", ".md", ".txt", ".url", ".lnk", ".exe", ".apk",
}

_TRANSFER_JUNK_EXTS = _ARCHIVE_EXTS | _NON_ARCHIVE_JUNK_EXTS

_YEAR_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
_NFO_TMDBID_RE = re.compile(
    r"(?:<tmdbid>\s*(\d+)\s*</tmdbid>|<uniqueid[^>]*type\s*=\s*['\"]tmdb['\"][^>]*>\s*(\d+)\s*</uniqueid>)",
    re.IGNORECASE,
)
_NFO_TITLE_RE = re.compile(r"<(?:title|originaltitle)>\s*([^<]{1,200})\s*</(?:title|originaltitle)>", re.IGNORECASE)
_NFO_YEAR_RE = re.compile(r"<year>\s*((?:19|20)\d{2})\s*</year>", re.IGNORECASE)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_MOVIE_SIZE_MIN_BYTES = 10 * 1024 * 1024  # 10 MiB 下限，避免预告片/样本误命中
_MOVIE_SIZE_TOLERANCE = 0.01  # R2-125: 大小 ±1%
_EXCLUDED_LIBRARY_SEGMENTS = frozenset({"_回收", "冗余", ".trash", "bdmv", "video_ts", "certificate"})


@dataclass(frozen=True, slots=True)
class ExistingEpisodeMeta:
    """v2.59.0 Stage 2: 库内已存在集/片的画质、体积、路径与入库时间元数据（仅来源本地缓存与台账）。"""

    ep_key: str
    file_name: str
    size: int | None
    resolution_rank: int
    hdr_tag: str
    full_path: str
    fid: str
    account_id: int | None
    account_name: str
    drive_type: str
    ingested_at: datetime | None = None
    quality_label: str = "unknown"


def _ensure_utc_dt(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_excluded_library_path(full_path: str | None, *, custom_redundant_root: str | None = None) -> bool:
    """排除 /_回收、/冗余、账号自定义冗余根目录、.trash、备份目录及蓝光 BDMV/VIDEO_TS 内部文件。"""
    text = str(full_path or "").strip().replace("\\", "/")
    if not text:
        return False
    if custom_redundant_root:
        from app.services.monitor_organize.redundant import is_path_in_custom_redundant_root

        if is_path_in_custom_redundant_root(text, custom_redundant_root):
            return True
    for seg in text.split("/"):
        low = seg.strip().lower()
        if not low:
            continue
        if low in _EXCLUDED_LIBRARY_SEGMENTS or low.startswith("_artifacts-backup"):
            return True
    return False


def is_transfer_junk(filename: str, *, allow_archives: bool = False) -> bool:
    """R2-108: 按视频+字幕扩展名白名单过滤非媒体文件（压缩包、文档、说明、临时文件等）。"""
    base = posixpath.basename(str(filename or "").strip()).lower()
    if not base:
        return False
    if base.endswith((".tar.gz", ".tar.bz2", ".tar.xz")):
        return not allow_archives
    ext = os.path.splitext(base)[1].lower()
    if not ext:
        # 无扩展名说明文件（如 README / LICENSE）默认视作非媒体杂文件
        return True
    if ext in _ARCHIVE_EXTS:
        return not allow_archives
    if ext in _MEDIA_WHITELIST_EXTS:
        return False
    return True

_VERSION_TAGS = (
    "沉浸版",
    "加更版",
    "抢鲜版",
    "抢先版",
    "纯享版",
    "纯享",
    "精编版",
    "超前企划",
    "先导片",
    "特别篇",
    "花絮",
    "番外",
    "未播",
    "幕后",
    "特辑",
    "彩蛋",
    "加更",
)

_PART_RE = re.compile(
    r"(?:(?<=[\s._\-第集期话（(\[【])|[0-9])([上中下])"
    r"(?=$|[\s._\-\(\[（【）)\]】]|版|期|集|篇|部|\.[a-zA-Z0-9]{2,5}$)"
)
_DATE_FULL_RE = re.compile(r"(?<!\d)(20\d{2})[.\-_年/]?([01]\d)[.\-_月/]?([0-3]\d)(?!\d)")
_DATE_SHORT_RE = re.compile(r"(?<!\d)([01]?\d)[.\-月]([0-3]?\d)(?:日|期)?(?=$|[\s._\-上中下])")
_SE_RE = re.compile(r"[Ss](\d{1,2})\s*[.\-_ ]?\s*[Ee](\d{1,4})(?!\d)")
_EP_ONLY_RE = re.compile(r"(?:(?<![A-Za-z0-9])[Ee][Pp]?(\d{1,4})(?!\d)|第\s*(\d{1,4})\s*[集期话部篇])")


def _norm_title(text: str | None) -> str:
    raw = str(text or "").strip().lower()
    if not raw:
        return ""
    # 去掉括号内年份/补充标记及标点空格
    raw = re.sub(r"[（(]\s*(?:19|20)\d{2}\s*[）)]", "", raw)
    raw = re.sub(r"[（(][^）)]{0,24}[）)]", "", raw)
    raw = re.sub(r"[\s._\-·:：,，!！?？/\\]+", "", raw)
    return raw


def _strip_video_ext(name: str) -> str:
    base = posixpath.basename(str(name or "").strip())
    low = base.lower()
    for compound in (".tar.gz", ".tar.bz2", ".tar.xz"):
        if low.endswith(compound):
            return base[: -len(compound)]
    root, ext = os.path.splitext(base)
    if ext.lower() in _VIDEO_EXTS or ext.lower() in _ARCHIVE_EXTS:
        return root
    return base


def _extract_version_and_part(name: str) -> tuple[str, str]:
    stem = _strip_video_ext(name)
    version = ""
    for tag in _VERSION_TAGS:
        if tag in stem:
            version = tag
            break
    part = ""
    pm = _PART_RE.search(stem)
    if pm:
        part = pm.group(1)
    elif stem.endswith(("上", "中", "下")) and len(stem) >= 2:
        part = stem[-1]
    return version, part


def _extract_year(text: str | None) -> str | None:
    raw = str(text or "")
    if not raw:
        return None
    matches = _YEAR_RE.findall(raw)
    if not matches:
        return None
    for candidate in reversed(matches):
        yr = int(candidate)
        if 1920 <= yr <= 2099:
            return candidate
    return None


def _extract_movie_title_tokens(filename: str, *, full_path: str = "") -> tuple[list[str], str | None]:
    """R2-125: 提取电影标题候选（兼容中英双语文件名与父目录）与年份。"""
    raw = str(filename or "").strip()
    stem = _strip_video_ext(raw)
    year = _extract_year(stem)
    parent_dir = ""
    if full_path:
        parent_dir = posixpath.basename(posixpath.dirname(str(full_path).strip().rstrip("/")))
        if not year and parent_dir:
            year = _extract_year(parent_dir)

    candidates: list[str] = []

    def _add_candidate(val: str | None) -> None:
        tok = _norm_title(val)
        if tok and len(tok) >= 2 and tok not in candidates:
            candidates.append(tok)

    # 1. 通过 identify.parse_media_name 抽取结构化标题与年份
    try:
        parsed = identify.parse_media_name(raw)
        if getattr(parsed, "title", None):
            _add_candidate(str(parsed.title))
        if not year and getattr(parsed, "year", None):
            year = str(parsed.year)
    except Exception as exc:
        logger.debug("解析电影标题失败 raw=%r err=%s", raw, exc)

    # 2. 截取年份/分辨率之前的前缀，并拆分中英双语段（如 沙丘2.Dune.Part.Two.2024）
    prefix = stem
    if year:
        idx = prefix.find(year)
        if idx > 0:
            prefix = prefix[:idx]
    prefix = re.split(
        r"(?i)(?:2160p|1080p|720p|4k|uhd|hdr|dv|bluray|remux|web[\-.]?dl|webrip|h\.?26[45]|x26[45]|hevc|aac|dts|atmos)",
        prefix,
        maxsplit=1,
    )[0]
    _add_candidate(prefix)
    # 若同时包含中文与英文，分别提取中文段和英文段作为独立候选
    cjk_part = "".join(re.findall(r"[\u4e00-\u9fff0-9]+", prefix))
    if cjk_part and _CJK_RE.search(cjk_part):
        _add_candidate(cjk_part)
    latin_part = " ".join(re.findall(r"[A-Za-z][A-Za-z0-9']*", prefix))
    if latin_part:
        _add_candidate(latin_part)

    # 3. 父目录名（常见形如 `沙丘2 (2024)` / `Dune Part Two (2024)`）
    if parent_dir and parent_dir.lower() not in {"movies", "movie", "film", "films", "电影", "华语电影", "外语电影", "欧美电影", "日韩电影"}:
        _add_candidate(parent_dir)

    return candidates, year


def _titles_conflict_same_script(cand_titles: list[str], lib_title_norm: str) -> bool:
    """大小 ±1% 兜底守卫：同语种且标题明确不同（互不包含）时不误判为同一电影；跨语种（中 vs 英）允许通过大小匹配。"""
    if not lib_title_norm or not cand_titles:
        return False
    lib_has_cjk = bool(_CJK_RE.search(lib_title_norm))
    for ct in cand_titles:
        if not ct:
            continue
        if ct == lib_title_norm or ct in lib_title_norm or lib_title_norm in ct:
            return False
    # 存在任意跨语种候选（中 vs 英）时不判冲突，允许大小 ±1% 命中
    for ct in cand_titles:
        if bool(_CJK_RE.search(ct)) != lib_has_cjk:
            return False
    return True


def _collect_local_nfo_movie_keys(db: Session, *, strm_root_dirs: Iterable[str] | None = None) -> set[tuple[str, ...]]:
    """R2-125 Tier 1: 扫描本地 STRM/媒体目录的电影 .nfo（`<tmdbid>` 与 `<title>/<year>`）。"""
    roots: list[Path] = []
    seen_roots: set[str] = set()

    def _add_root(raw_dir: str | None) -> None:
        text = str(raw_dir or "").strip()
        if not text:
            return
        try:
            resolved = str(Path(text))
        except Exception as exc:
            logger.debug("解析本地 STRM 目录失败 raw=%r err=%s", text, exc)
            return
        if resolved in seen_roots:
            return
        seen_roots.add(resolved)
        p = Path(resolved)
        if p.exists() and p.is_dir():
            roots.append(p)

    if strm_root_dirs is not None:
        for d in strm_root_dirs:
            _add_root(d)
    else:
        try:
            from app.services import dl302_settings

            cfg = dl302_settings.load_dl302_config(dl302_settings.get_or_create_dl302_setting(db))
            _add_root(cfg.get("strm_root_dir") or cfg.get("strm_save_dir"))
        except Exception as exc:
            logger.debug("读取 dl302_settings 配置以扫描 .nfo 失败: %s", exc)

    keys: set[tuple[str, ...]] = set()
    scanned_nfos = 0
    max_nfo_scan = 2000
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(root):
            # m-17: 跳过 .trash / 隐藏目录 / _artifacts-backup* 等备份隔离目录，防止历史备份 NFO 污染判重集
            dirnames[:] = [
                d
                for d in dirnames
                if d
                and not d.startswith(".")
                and not d.startswith("_artifacts-backup")
                and d.lower() not in {".trash", "_回收", "冗余"}
            ]
            if scanned_nfos >= max_nfo_scan:
                break
            low_files = {fn.lower(): fn for fn in filenames}
            has_media_file = any(
                os.path.splitext(lf)[1] in _VIDEO_EXTS for lf in low_files
            )
            if not has_media_file:
                continue
            for lf, orig_fn in low_files.items():
                if not lf.endswith(".nfo"):
                    continue
                if lf in {"tvshow.nfo", "season.nfo"}:
                    continue
                scanned_nfos += 1
                if scanned_nfos > max_nfo_scan:
                    break
                nfo_path = Path(dirpath) / orig_fn
                if nfo_path.is_symlink():
                    continue
                try:
                    if nfo_path.stat().st_size > 65536:
                        continue
                    content = nfo_path.read_text(encoding="utf-8", errors="ignore")
                except Exception as exc:
                    logger.debug("读取电影 NFO 失败 path=%s err=%s", nfo_path, exc)
                    continue
                low_content = content.lower()
                if "<episodedetails" in low_content or "<tvshow" in low_content:
                    continue
                m_tid = _NFO_TMDBID_RE.search(content)
                if m_tid:
                    tid = m_tid.group(1) or m_tid.group(2)
                    if tid and tid.isdigit():
                        keys.add(("movie_tmdb", str(int(tid))))
                m_yr = _NFO_YEAR_RE.search(content)
                nfo_year = m_yr.group(1) if m_yr else _extract_year(os.path.basename(dirpath))
                if nfo_year:
                    for raw_t in _NFO_TITLE_RE.findall(content):
                        nt = _norm_title(raw_t)
                        if nt and len(nt) >= 2:
                            keys.add(("movie_ty", nt, nfo_year))
    return keys


def extract_episode_signature(filename: str, *, full_path: str = "") -> dict[str, Any]:
    """从单个文件名提取 (season, episode, period, part, version, keys) 及电影标题/年份元数据。

    返回 keys: tuple[tuple[str, ...], ...]，可用于集合精确匹配。
    """
    raw = str(filename or "").strip()
    stem = _strip_video_ext(raw)
    version, part = _extract_version_and_part(stem)

    season: int | None = None
    episode: int | None = None
    period: str | None = None

    m_se = _SE_RE.search(stem)
    if m_se:
        season = int(m_se.group(1))
        episode = int(m_se.group(2))
    else:
        m_ep = _EP_ONLY_RE.search(stem)
        if m_ep:
            ep_str = m_ep.group(1) or m_ep.group(2)
            if ep_str and ep_str.isdigit():
                season = 1
                episode = int(ep_str)

    m_df = _DATE_FULL_RE.search(stem)
    if m_df:
        yr, mo, dy = int(m_df.group(1)), int(m_df.group(2)), int(m_df.group(3))
        if 1 <= mo <= 12 and 1 <= dy <= 31:
            period = f"{yr:04d}{mo:02d}{dy:02d}"
    else:
        m_ds = _DATE_SHORT_RE.search(stem)
        if m_ds:
            mo, dy = int(m_ds.group(1)), int(m_ds.group(2))
            if 1 <= mo <= 12 and 1 <= dy <= 31:
                period = f"{mo:02d}{dy:02d}"

    # 若正则未抽到集号，回退到 identify.parse_media_name + parse_variety_tags
    if season is None and episode is None and period is None:
        try:
            parsed = identify.parse_media_name(raw)
            if parsed.episode is not None:
                season = 0 if parsed.season == 0 else int(parsed.season or 1)
                episode = int(parsed.episode)
            else:
                p_attr = getattr(parsed, "period", None)
                if p_attr:
                    period = str(p_attr)
                else:
                    vtags = identify.parse_variety_tags(raw)
                    p_no = vtags.get("period_no") if isinstance(vtags, dict) else None
                    if p_no:
                        period = str(p_no)
        except Exception as exc:
            logger.debug("identify.parse_media_name 解析集号失败 raw=%r err=%s", raw, exc)

    keys: list[tuple[str, ...]] = []
    if episode is not None:
        s_val = 1 if season is None else int(season)
        keys.append(("se", str(s_val), str(episode), part, version))
    if period:
        keys.append(("period", period, part, version))
        if len(period) == 8:
            keys.append(("period_md", period[4:], part, version))
        elif len(period) == 4:
            keys.append(("period_md", period, part, version))

    movie_titles: list[str] = []
    movie_year: str | None = None
    if episode is None and period is None:
        movie_titles, movie_year = _extract_movie_title_tokens(raw, full_path=full_path)
        if movie_year:
            for mt in movie_titles:
                key = ("movie_ty", mt, movie_year)
                if key not in keys:
                    keys.append(key)

    return {
        "season": season,
        "episode": episode,
        "period": period,
        "part": part,
        "version": version,
        "movie_year": movie_year,
        "movie_titles": tuple(movie_titles),
        "keys": tuple(keys),
    }


def _path_matches_work(full_path: str, work_tokens: list[str]) -> bool:
    if not work_tokens:
        return False
    norm_p = _norm_title(full_path)
    if not norm_p:
        return False
    return any(tok in norm_p for tok in work_tokens if len(tok) >= 2)


def collect_library_existing_episodes(
    db: Session,
    *,
    account_name: str | None = None,
    account_names: Iterable[str] | None = None,
    taskname: str = "",
    tmdb_series_title: str | None = None,
    tmdb_id: int | None = None,
    media_type: str | None = None,
    strm_root_dirs: Iterable[str] | None = None,
) -> set[tuple[str, ...]]:
    """F-078 + R2-125: 从目标网盘 lsdir 缓存、本地 .nfo 与已整理台账收集该作品已入库的集/期或电影签名集合。"""
    work_tokens: list[str] = []
    for raw_name in (taskname, tmdb_series_title):
        t = _norm_title(raw_name)
        if t and len(t) >= 2 and t not in work_tokens:
            work_tokens.append(t)
    if not work_tokens and not tmdb_id:
        return set()

    existing_keys: set[tuple[str, ...]] = set()
    is_movie_hint = str(media_type or "").strip().lower() == "movie"

    # 0. R2-125 Tier 1: 本地 STRM/媒体目录电影 .nfo（`<tmdbid>` 与 `<title>/<year>`）
    try:
        nfo_keys = _collect_local_nfo_movie_keys(db, strm_root_dirs=strm_root_dirs)
        if tmdb_id and int(tmdb_id) > 0:
            target_tid_key = ("movie_tmdb", str(int(tmdb_id)))
            if target_tid_key in nfo_keys:
                existing_keys.add(target_tid_key)
        for k in nfo_keys:
            if k[0] == "movie_ty":
                if is_movie_hint or any(wt in k[1] or k[1] in wt for wt in work_tokens):
                    existing_keys.add(k)
    except Exception as exc:
        logger.debug("扫描本地电影 NFO 判重签名失败: %s", exc)

    # 1. 从 DriveAccountLsdirCache（已扫描的媒体库缓存）收集，并记录各账号实时缓存索引以核验历史台账
    from app.services.monitor_organize.redundant import get_effective_custom_redundant_roots_map

    custom_redundant_by_acc = get_effective_custom_redundant_roots_map(db)
    cached_paths_by_acc: dict[int, set[str]] = {}
    latest_cache_scan_by_acc: dict[int, datetime] = {}
    accounts_with_cache: set[int] = set()
    acc_name_to_id: dict[str, int] = {}
    try:
        all_acc_rows = db.execute(select(DriveAccount.id, DriveAccount.name, DriveAccount.enabled)).all()
        for aid_row, aname_row, _aen in all_acc_rows:
            if aname_row:
                acc_name_to_id[str(aname_row).strip()] = int(aid_row)

        acc_ids: list[int] = []
        requested_names: list[str] = []
        for nm in account_names or ():
            s = str(nm or "").strip()
            if s and s not in requested_names:
                requested_names.append(s)
        if account_name and str(account_name).strip():
            s = str(account_name).strip()
            if s not in requested_names:
                requested_names.append(s)
        for nm in requested_names:
            aid = acc_name_to_id.get(nm)
            if aid is not None and int(aid) not in acc_ids:
                acc_ids.append(int(aid))
        if not acc_ids:
            acc_ids = [int(aid_row) for aid_row, _an, aen in all_acc_rows if aen]

        if acc_ids:
            # 统计哪些账号已经具备 lsdir 缓存及最新扫描时间（含仅剩目录的情况）
            scan_stats = db.execute(
                select(
                    DriveAccountLsdirCache.account_id,
                    func.max(DriveAccountLsdirCache.scanned_at),
                )
                .where(DriveAccountLsdirCache.account_id.in_(acc_ids))
                .group_by(DriveAccountLsdirCache.account_id)
            ).all()
            for stat_aid, stat_max_dt in scan_stats:
                aid_int = int(stat_aid)
                accounts_with_cache.add(aid_int)
                cached_paths_by_acc.setdefault(aid_int, set())
                if stat_max_dt is not None:
                    if stat_max_dt.tzinfo is None:
                        stat_max_dt = stat_max_dt.replace(tzinfo=timezone.utc)
                    latest_cache_scan_by_acc[aid_int] = stat_max_dt

            # m-17: 改为按主键游标分页读取 lsdir_cache（WHERE id > last_id ORDER BY id LIMIT 5000），杜绝百万级大库 OOM
            from app.services.dl302_strm import is_staging_path

            last_cache_id = 0
            while True:
                batch_rows = (
                    db.execute(
                        select(
                            DriveAccountLsdirCache.id,
                            DriveAccountLsdirCache.account_id,
                            DriveAccountLsdirCache.full_path,
                            DriveAccountLsdirCache.name,
                            DriveAccountLsdirCache.size,
                        )
                        .where(
                            DriveAccountLsdirCache.account_id.in_(acc_ids),
                            DriveAccountLsdirCache.is_dir.is_(False),
                            DriveAccountLsdirCache.id > last_cache_id,
                        )
                        .order_by(DriveAccountLsdirCache.id.asc())
                        .limit(5000)
                    )
                    .all()
                )
                if not batch_rows:
                    break
                last_cache_id = int(batch_rows[-1][0])
                for _rid, row_aid, full_path, name, size in batch_rows:
                    fp = str(full_path or "")
                    norm_fp = "/" + fp.replace("\\", "/").strip("/")
                    cached_paths_by_acc.setdefault(int(row_aid), set()).add(norm_fp.lower())
                    # F-110 + R2-129 + v2.60.0: 暂存转存目录、回收/冗余及账号自定义冗余目录不计入「媒体库已有」判重源
                    if is_staging_path(fp) or _is_excluded_library_path(
                        norm_fp,
                        custom_redundant_root=custom_redundant_by_acc.get(int(row_aid)),
                    ):
                        continue
                    fn = str(name or posixpath.basename(fp))
                    ext = os.path.splitext(fn)[1].lower()
                    if ext not in _VIDEO_EXTS:
                        continue
                    work_matched = _path_matches_work(fp, work_tokens)
                    sig = extract_episode_signature(fn, full_path=fp)
                    if work_matched:
                        existing_keys.update(sig["keys"])
                        # 电影文件额外记录 work_token + 年份，以及大小 ±1% 签名
                        if sig["episode"] is None and sig["period"] is None:
                            yr = sig.get("movie_year")
                            if yr:
                                for wt in work_tokens:
                                    existing_keys.add(("movie_ty", wt, str(yr)))
                            if size is not None and int(size) >= _MOVIE_SIZE_MIN_BYTES:
                                lib_title = (sig.get("movie_titles") or ("",))[0]
                                existing_keys.add(("movie_size", str(int(size)), lib_title))
                    elif is_movie_hint and sig["episode"] is None and sig["period"] is None:
                        # 电影任务下，即便目录/文件名是外文名（未命中中文 taskname），仍保留 Tier 2（标题+年份）与 Tier 3（大小±1%）
                        for k in sig["keys"]:
                            if k[0] == "movie_ty":
                                existing_keys.add(k)
                        if size is not None and int(size) >= _MOVIE_SIZE_MIN_BYTES:
                            lib_title = (sig.get("movie_titles") or ("",))[0]
                            existing_keys.add(("movie_size", str(int(size)), lib_title))
    except Exception as exc:
        logger.debug("收集 lsdir 缓存已入库集号失败: %s", exc)

    # 2. 从 MonitorFileRecord（已应用入库台账）补充，但必须与实时缓存/本地文件交叉核验，
    #    防止用户已在 Emby/网盘手动删除作品后仍被历史 applied 台账永久幽灵跳过（v2.39.14）
    try:
        now_utc = datetime.now(timezone.utc)
        grace_cutoff = now_utc - timedelta(minutes=5)
        target_acc_names = {
            str(x or "").strip()
            for x in ([account_name] if account_name else []) + list(account_names or [])
            if str(x or "").strip()
        }
        target_acc_name = str(account_name or "").strip()

        mrows = db.execute(
            select(
                MonitorFileRecord.dest_path,
                MonitorFileRecord.identified_json,
                MonitorFileRecord.plan_json,
                MonitorFileRecord.name,
                MonitorFileRecord.size,
                MonitorFileRecord.processed_at,
                MonitorFileRecord.updated_at,
                MonitorSource.source_type,
                MonitorSource.account_name,
            )
            .outerjoin(MonitorSource, MonitorFileRecord.source_id == MonitorSource.id)
            .where(MonitorFileRecord.status.in_(("applied", "organized", "done")))
            .order_by(MonitorFileRecord.id.desc())
            .limit(2000)
        ).all()
        for dest_path, identified_json, plan_json_raw, rec_name, rec_size, rec_proc_at, rec_upd_at, src_type, src_acc_name in mrows:
            tp = str(dest_path or "")
            src_type_s = str(src_type or "account").strip().lower()
            plan_target_acc = ""
            if plan_json_raw:
                try:
                    pj_obj = json.loads(plan_json_raw)
                    if isinstance(pj_obj, dict):
                        plan_target_acc = str(pj_obj.get("target_account_name") or pj_obj.get("target_account") or "").strip()
                except (ValueError, TypeError):
                    plan_target_acc = ""
            src_acc_s = plan_target_acc or str(src_acc_name or "").strip()

            # 指定了目标账号集合时，不串读其他网盘账号的历史整理台账（含 offline 云盘离线源）
            if target_acc_names and src_type_s != "local" and src_acc_s and src_acc_s not in target_acc_names:
                continue

            # 实时存在性核验：已删除文件不再作为「媒体库已存在」判重依据
            # m-17: source_type="offline" 属于云盘离线下载（dest_path 为云端路径），严禁按本地磁盘 Path.is_file() 误丢弃
            if src_type_s == "local":
                if tp and not Path(tp).is_file():
                    continue
            else:
                rec_aid = acc_name_to_id.get(src_acc_s)
                if rec_aid is None and target_acc_name:
                    rec_aid = acc_name_to_id.get(target_acc_name)
                if tp and _is_excluded_library_path(
                    tp,
                    custom_redundant_root=custom_redundant_by_acc.get(rec_aid) if rec_aid is not None else None,
                ):
                    continue
                if rec_aid is not None and rec_aid in accounts_with_cache:
                    norm_tp = ("/" + tp.replace("\\", "/").strip("/")).lower() if tp else ""
                    if not norm_tp or norm_tp not in cached_paths_by_acc.get(rec_aid, set()):
                        # 仅对 5 分钟内刚整理完成且晚于上次 lsdir 扫描的新文件给予短暂宽限，避免连跑重复转存
                        rec_ts = rec_proc_at or rec_upd_at
                        if rec_ts is not None and rec_ts.tzinfo is None:
                            rec_ts = rec_ts.replace(tzinfo=timezone.utc)
                        last_scan = latest_cache_scan_by_acc.get(rec_aid)
                        in_recent_grace = (
                            rec_ts is not None
                            and rec_ts >= grace_cutoff
                            and (last_scan is None or rec_ts > last_scan)
                        )
                        if not in_recent_grace:
                            continue

            ident: dict[str, Any] = {}
            if identified_json:
                try:
                    parsed_ident = json.loads(identified_json)
                    if isinstance(parsed_ident, dict):
                        ident = parsed_ident
                except Exception as exc:
                    logger.debug("解析 MonitorFileRecord.identified_json 失败: %s", exc)
            rec_tmdb_id = ident.get("tmdb_id")
            rec_title = str(ident.get("title") or "")
            rec_media_type = str(ident.get("media_type") or "").strip().lower()
            rec_year = str(ident.get("year") or "").strip() or None
            sn = ident.get("season")
            ep = ident.get("episode")

            tmdb_matched = bool(tmdb_id and int(tmdb_id) > 0 and rec_tmdb_id and int(rec_tmdb_id) == int(tmdb_id))
            work_matched = _path_matches_work(tp, work_tokens) or _path_matches_work(rec_title, work_tokens)
            if not (tmdb_matched or work_matched):
                continue

            if rec_media_type == "movie" or (ep is None and is_movie_hint):
                if rec_tmdb_id and int(rec_tmdb_id) > 0:
                    existing_keys.add(("movie_tmdb", str(int(rec_tmdb_id))))
                norm_rt = _norm_title(rec_title)
                if norm_rt and rec_year:
                    existing_keys.add(("movie_ty", norm_rt, rec_year))
                if tp:
                    sig = extract_episode_signature(posixpath.basename(tp), full_path=tp)
                    existing_keys.update(sig["keys"])
                if rec_size and int(rec_size) >= _MOVIE_SIZE_MIN_BYTES:
                    existing_keys.add(("movie_size", str(int(rec_size)), norm_rt))
            else:
                if tp:
                    sig = extract_episode_signature(posixpath.basename(tp), full_path=tp)
                    existing_keys.update(sig["keys"])
                if ep is not None:
                    v_tag, p_tag = _extract_version_and_part(posixpath.basename(tp or rec_name or ""))
                    existing_keys.add(("se", str(1 if sn is None else int(sn)), str(int(ep)), p_tag, v_tag))
    except Exception as exc:
        logger.debug("收集整理台账已入库集号失败: %s", exc)

    return existing_keys


def collect_library_existing_episodes_detailed(
    db: Session,
    *,
    account_name: str | None = None,
    account_names: Iterable[str] | None = None,
    taskname: str = "",
    tmdb_series_title: str | None = None,
    tmdb_id: int | None = None,
    media_type: str | None = None,
) -> dict[str, list[ExistingEpisodeMeta]]:
    """v2.59.0 Stage 2: 从本地 lsdir_cache 与 MonitorFileRecord 收集带画质/体积/入库时间的库内集数元数据（零外网调用）。"""
    from app.services.dl302_strm import is_staging_path
    from app.services.drama_quality_policy import derive_episode_key, parse_media_quality

    work_tokens: list[str] = []
    for raw_name in (taskname, tmdb_series_title):
        t = _norm_title(raw_name)
        if t and len(t) >= 2 and t not in work_tokens:
            work_tokens.append(t)
    if not work_tokens and not tmdb_id:
        return {}

    is_movie_hint = str(media_type or "").strip().lower() == "movie"
    eff_media_type = "movie" if is_movie_hint else "tv"

    result: dict[str, list[ExistingEpisodeMeta]] = {}
    # (account_id_or_none, norm_path_lower) -> (ep_key, index_in_list) 用于去重与台账入库时间对齐
    index_by_acc_path: dict[tuple[int | None, str], tuple[str, int]] = {}
    seen_identities: set[tuple[int | None, str, str]] = set()

    def _add_meta(meta: ExistingEpisodeMeta) -> None:
        norm_p = ("/" + meta.full_path.replace("\\", "/").strip("/")).lower() if meta.full_path else ""
        identity = (meta.account_id, str(meta.fid or "").strip(), norm_p)
        if identity in seen_identities:
            return
        seen_identities.add(identity)
        bucket = result.setdefault(meta.ep_key, [])
        bucket.append(meta)
        if norm_p:
            index_by_acc_path[(meta.account_id, norm_p)] = (meta.ep_key, len(bucket) - 1)

    from app.services.monitor_organize.redundant import get_effective_custom_redundant_roots_map

    custom_redundant_by_acc = get_effective_custom_redundant_roots_map(db)
    cached_paths_by_acc: dict[int, set[str]] = {}
    latest_cache_scan_by_acc: dict[int, datetime] = {}
    accounts_with_cache: set[int] = set()
    acc_name_to_id: dict[str, int] = {}
    acc_info_by_id: dict[int, tuple[str, str]] = {}

    # 1. 从 DriveAccountLsdirCache 主键游标分页收集（排除暂存目录、回收/冗余、账号自定义冗余目录与 BDMV/VIDEO_TS）
    try:
        all_acc_rows = db.execute(
            select(DriveAccount.id, DriveAccount.name, DriveAccount.drive_type, DriveAccount.enabled)
        ).all()
        for aid_row, aname_row, adrive_row, _aen in all_acc_rows:
            aid_int = int(aid_row)
            aname_s = str(aname_row or "").strip()
            adrive_s = str(adrive_row or "").strip().lower()
            acc_info_by_id[aid_int] = (aname_s, adrive_s)
            if aname_s:
                acc_name_to_id[aname_s] = aid_int

        acc_ids: list[int] = []
        requested_names: list[str] = []
        for nm in account_names or ():
            s = str(nm or "").strip()
            if s and s not in requested_names:
                requested_names.append(s)
        if account_name and str(account_name).strip():
            s = str(account_name).strip()
            if s not in requested_names:
                requested_names.append(s)
        for nm in requested_names:
            aid = acc_name_to_id.get(nm)
            if aid is not None and aid not in acc_ids:
                acc_ids.append(aid)
        if not acc_ids:
            acc_ids = [int(aid_row) for aid_row, _an, _ad, aen in all_acc_rows if aen]

        if acc_ids:
            scan_stats = db.execute(
                select(
                    DriveAccountLsdirCache.account_id,
                    func.max(DriveAccountLsdirCache.scanned_at),
                )
                .where(DriveAccountLsdirCache.account_id.in_(acc_ids))
                .group_by(DriveAccountLsdirCache.account_id)
            ).all()
            for stat_aid, stat_max_dt in scan_stats:
                aid_int = int(stat_aid)
                accounts_with_cache.add(aid_int)
                cached_paths_by_acc.setdefault(aid_int, set())
                if stat_max_dt is not None:
                    latest_cache_scan_by_acc[aid_int] = _ensure_utc_dt(stat_max_dt)  # type: ignore[assignment]

            last_cache_id = 0
            while True:
                batch_rows = (
                    db.execute(
                        select(
                            DriveAccountLsdirCache.id,
                            DriveAccountLsdirCache.account_id,
                            DriveAccountLsdirCache.drive_type,
                            DriveAccountLsdirCache.fid,
                            DriveAccountLsdirCache.full_path,
                            DriveAccountLsdirCache.name,
                            DriveAccountLsdirCache.size,
                            DriveAccountLsdirCache.updated_at_remote,
                            DriveAccountLsdirCache.created_at,
                            DriveAccountLsdirCache.updated_at,
                        )
                        .where(
                            DriveAccountLsdirCache.account_id.in_(acc_ids),
                            DriveAccountLsdirCache.is_dir.is_(False),
                            DriveAccountLsdirCache.id > last_cache_id,
                        )
                        .order_by(DriveAccountLsdirCache.id.asc())
                        .limit(5000)
                    )
                    .all()
                )
                if not batch_rows:
                    break
                last_cache_id = int(batch_rows[-1][0])
                for (
                    _rid,
                    row_aid,
                    row_drive_type,
                    row_fid,
                    full_path,
                    name,
                    size,
                    updated_at_remote,
                    created_at,
                    updated_at,
                ) in batch_rows:
                    aid_int = int(row_aid)
                    fp = str(full_path or "")
                    norm_fp = "/" + fp.replace("\\", "/").strip("/") if fp.strip("/") else "/"
                    cached_paths_by_acc.setdefault(aid_int, set()).add(norm_fp.lower())

                    if is_staging_path(norm_fp) or _is_excluded_library_path(
                        norm_fp,
                        custom_redundant_root=custom_redundant_by_acc.get(aid_int),
                    ):
                        continue
                    fn = str(name or posixpath.basename(norm_fp)).strip()
                    ext = os.path.splitext(fn)[1].lower()
                    if ext not in _VIDEO_EXTS or ext == ".strm":
                        continue

                    work_matched = _path_matches_work(norm_fp, work_tokens)
                    if not work_matched and is_movie_hint:
                        sig = extract_episode_signature(fn, full_path=norm_fp)
                        if sig["episode"] is None and sig["period"] is None:
                            for mt in sig.get("movie_titles") or ():
                                if any(wt == mt or wt in mt or mt in wt for wt in work_tokens):
                                    work_matched = True
                                    break
                    if not work_matched:
                        continue

                    ep_key = derive_episode_key(fn, media_type=eff_media_type, taskname=taskname)
                    size_int = int(size) if size is not None and not isinstance(size, bool) and int(size) >= 0 else None
                    q_info = parse_media_quality(fn, file_size=size_int)
                    acc_name_s, acc_drive_s = acc_info_by_id.get(aid_int, ("", ""))
                    eff_drive = str(row_drive_type or acc_drive_s or "").strip().lower()

                    if updated_at_remote is not None:
                        ingested = _ensure_utc_dt(updated_at_remote)
                    elif created_at is not None and updated_at is not None:
                        c_dt = _ensure_utc_dt(created_at)
                        u_dt = _ensure_utc_dt(updated_at)
                        ingested = min(c_dt, u_dt) if (c_dt and u_dt) else (u_dt or c_dt)
                    else:
                        ingested = _ensure_utc_dt(updated_at or created_at)

                    _add_meta(
                        ExistingEpisodeMeta(
                            ep_key=ep_key,
                            file_name=fn,
                            size=size_int,
                            resolution_rank=q_info.rank,
                            hdr_tag=q_info.hdr_tag,
                            full_path=norm_fp,
                            fid=str(row_fid or "").strip(),
                            account_id=aid_int,
                            account_name=acc_name_s,
                            drive_type=eff_drive,
                            ingested_at=ingested,
                            quality_label=q_info.label,
                        )
                    )
    except Exception as exc:
        logger.debug("收集 lsdir 缓存详细集数元数据失败: %s", exc)

    # 2. 从 MonitorFileRecord 补充刚入库或台账入库时间（交叉核验存在性，防幽灵记录）
    try:
        now_utc = datetime.now(timezone.utc)
        grace_cutoff = now_utc - timedelta(minutes=5)
        target_acc_names = {
            str(x or "").strip()
            for x in ([account_name] if account_name else []) + list(account_names or [])
            if str(x or "").strip()
        }
        target_acc_name = str(account_name or "").strip()

        mrows = db.execute(
            select(
                MonitorFileRecord.dest_path,
                MonitorFileRecord.identified_json,
                MonitorFileRecord.plan_json,
                MonitorFileRecord.fid,
                MonitorFileRecord.name,
                MonitorFileRecord.size,
                MonitorFileRecord.processed_at,
                MonitorFileRecord.created_at,
                MonitorFileRecord.updated_at,
                MonitorSource.source_type,
                MonitorSource.account_name,
            )
            .outerjoin(MonitorSource, MonitorFileRecord.source_id == MonitorSource.id)
            .where(MonitorFileRecord.status.in_(("applied", "organized", "done")))
            .order_by(MonitorFileRecord.id.desc())
            .limit(2000)
        ).all()

        for (
            dest_path,
            identified_json,
            plan_json_raw,
            rec_fid,
            rec_name,
            rec_size,
            rec_proc_at,
            rec_created_at,
            rec_upd_at,
            src_type,
            src_acc_name,
        ) in mrows:
            tp = str(dest_path or "").strip()
            if not tp:
                continue
            norm_tp = "/" + tp.replace("\\", "/").strip("/")
            if is_staging_path(norm_tp) or _is_excluded_library_path(norm_tp):
                continue

            src_type_s = str(src_type or "account").strip().lower()
            plan_target_acc = ""
            if plan_json_raw:
                try:
                    pj_obj = json.loads(plan_json_raw)
                    if isinstance(pj_obj, dict):
                        plan_target_acc = str(pj_obj.get("target_account_name") or pj_obj.get("target_account") or "").strip()
                except (ValueError, TypeError) as exc:
                    logger.debug("解析 MonitorFileRecord.plan_json 失败: %s", exc)
            raw_src_acc = str(src_acc_name or "").strip()
            src_acc_s = plan_target_acc or raw_src_acc
            is_cross_account_org = bool(plan_target_acc and raw_src_acc and plan_target_acc != raw_src_acc)

            if target_acc_names:
                if src_type_s == "local" and "local" not in {x.lower() for x in target_acc_names}:
                    continue
                if src_type_s != "local" and src_acc_s and src_acc_s not in target_acc_names:
                    continue

            rec_aid: int | None = None
            rec_drive = "local" if src_type_s == "local" else ""
            if src_type_s == "local":
                if not Path(tp).is_file():
                    continue
            else:
                rec_aid = acc_name_to_id.get(src_acc_s)
                if rec_aid is None and target_acc_name:
                    rec_aid = acc_name_to_id.get(target_acc_name)
                if _is_excluded_library_path(
                    norm_tp,
                    custom_redundant_root=custom_redundant_by_acc.get(rec_aid) if rec_aid is not None else None,
                ):
                    continue
                if rec_aid is not None:
                    aname_s, adrive_s = acc_info_by_id.get(rec_aid, (src_acc_s, ""))
                    src_acc_s = aname_s or src_acc_s
                    rec_drive = adrive_s
                if rec_aid is not None and rec_aid in accounts_with_cache:
                    if norm_tp.lower() not in cached_paths_by_acc.get(rec_aid, set()):
                        rec_ts = _ensure_utc_dt(rec_proc_at or rec_upd_at)
                        last_scan = latest_cache_scan_by_acc.get(rec_aid)
                        in_recent_grace = (
                            rec_ts is not None
                            and rec_ts >= grace_cutoff
                            and (last_scan is None or rec_ts > last_scan)
                        )
                        if not in_recent_grace:
                            continue

            fn = posixpath.basename(norm_tp) or str(rec_name or "").strip()
            ext = os.path.splitext(fn)[1].lower()
            if ext not in _VIDEO_EXTS or ext == ".strm":
                continue

            ident: dict[str, Any] = {}
            if identified_json:
                try:
                    parsed_ident = json.loads(identified_json)
                    if isinstance(parsed_ident, dict):
                        ident = parsed_ident
                except (ValueError, TypeError) as exc:
                    logger.debug("解析 MonitorFileRecord.identified_json 失败: %s", exc)

            rec_tmdb_id = ident.get("tmdb_id")
            rec_title = str(ident.get("title") or "")
            rec_media_type = str(ident.get("media_type") or "").strip().lower()
            sn = ident.get("season")
            ep = ident.get("episode")

            tmdb_matched = bool(tmdb_id and int(tmdb_id) > 0 and rec_tmdb_id and int(rec_tmdb_id) == int(tmdb_id))
            work_matched = _path_matches_work(norm_tp, work_tokens) or _path_matches_work(rec_title, work_tokens)
            if not (tmdb_matched or work_matched):
                continue

            rec_ingested = _ensure_utc_dt(rec_proc_at or rec_created_at or rec_upd_at)
            existing_loc = index_by_acc_path.get((rec_aid, norm_tp.lower()))
            if existing_loc is not None:
                ex_key, ex_idx = existing_loc
                if rec_ingested is not None and ex_key in result and 0 <= ex_idx < len(result[ex_key]):
                    cur = result[ex_key][ex_idx]
                    result[ex_key][ex_idx] = ExistingEpisodeMeta(
                        ep_key=cur.ep_key,
                        file_name=cur.file_name,
                        size=cur.size,
                        resolution_rank=cur.resolution_rank,
                        hdr_tag=cur.hdr_tag,
                        full_path=cur.full_path,
                        fid=cur.fid,
                        account_id=cur.account_id,
                        account_name=cur.account_name,
                        drive_type=cur.drive_type,
                        ingested_at=rec_ingested,
                        quality_label=cur.quality_label,
                    )
                continue

            if is_movie_hint or rec_media_type == "movie":
                ep_key = "MOVIE"
            elif ep is not None:
                v_tag, p_tag = _extract_version_and_part(fn)
                suffix = f":{p_tag}" if p_tag else ""
                if v_tag:
                    suffix += f":{v_tag}"
                ep_key = f"S{1 if sn is None else int(sn):02d}E{int(ep):02d}{suffix}"
            else:
                ep_key = derive_episode_key(fn, media_type="tv", taskname=taskname)

            size_int = int(rec_size) if rec_size is not None and not isinstance(rec_size, bool) and int(rec_size) > 0 else None
            q_info = parse_media_quality(fn, file_size=size_int)
            raw_rec_fid = str(rec_fid or "").strip()
            if is_cross_account_org:
                eff_rec_fid = ""
            elif rec_drive in ("baidu", "local") or (raw_rec_fid.startswith("/") and raw_rec_fid != norm_tp):
                eff_rec_fid = norm_tp
            else:
                eff_rec_fid = raw_rec_fid
            _add_meta(
                ExistingEpisodeMeta(
                    ep_key=ep_key,
                    file_name=fn,
                    size=size_int,
                    resolution_rank=q_info.rank,
                    hdr_tag=q_info.hdr_tag,
                    full_path=norm_tp,
                    fid=eff_rec_fid,
                    account_id=rec_aid,
                    account_name=src_acc_s,
                    drive_type=rec_drive,
                    ingested_at=rec_ingested,
                    quality_label=q_info.label,
                )
            )
    except Exception as exc:
        logger.debug("收集整理台账详细集数元数据失败: %s", exc)

    return result


def should_skip_by_episode_dedup(
    filename: str,
    *,
    existing_keys: Iterable[tuple[str, ...]] | None = None,
    only_after_episode: int | None = None,
    only_after_season: int | None = None,
    file_size: int | None = None,
    task_tmdb_id: int | None = None,
    media_type: str | None = None,
    taskname: str | None = None,
) -> tuple[bool, str | None]:
    """判断单个待转存文件是否应被 F-078 按集/期判重、R2-125 电影三级判重或 only_after_episode 跳过。"""
    ext = os.path.splitext(str(filename or ""))[1].lower()
    if ext and ext not in _VIDEO_EXTS and ext not in _ARCHIVE_EXTS:
        return False, None

    sig = extract_episode_signature(filename)
    season = sig.get("season")
    episode = sig.get("episode")
    period = sig.get("period")

    # 1. only_after_episode 守卫
    if only_after_episode is not None and int(only_after_episode) > 0 and episode is not None:
        cutoff_ep = int(only_after_episode)
        cur_s = 1 if season is None else int(season)
        if only_after_season is not None and int(only_after_season) > 0:
            cutoff_s = int(only_after_season)
            if (cur_s, int(episode)) <= (cutoff_s, cutoff_ep):
                return True, f"集号 S{cur_s:02d}E{int(episode):02d} <= 设定起点 S{cutoff_s:02d}E{cutoff_ep:02d}（only_after_episode）"
        else:
            if int(episode) <= cutoff_ep:
                return True, f"集号 E{int(episode):02d} <= 设定起点 E{cutoff_ep:02d}（only_after_episode）"

    # 2. 目标媒体库已存在判重
    if existing_keys:
        key_set = existing_keys if isinstance(existing_keys, set) else set(existing_keys)
        # 2a. 剧集/综艺精确签名判重（R2-106）
        if episode is not None or period is not None:
            for k in sig.get("keys") or ():
                if k in key_set:
                    label = (
                        f"S{(1 if season is None else int(season)):02d}E{int(episode):02d}"
                        if episode is not None
                        else f"第{period}期"
                    )
                    extra_tag = "".join(x for x in (sig.get("part"), sig.get("version")) if x)
                    if extra_tag:
                        label = f"{label}({extra_tag})"
                    return True, f"目标媒体库已存在 {label}（按集判重跳过）"
        else:
            # 2b. R2-125 电影三级退化判重：.nfo tmdbid → 标题+年份 → 大小 ±1%
            # Tier 1: .nfo / 整理台账 tmdbid 精确命中
            if task_tmdb_id and int(task_tmdb_id) > 0:
                if ("movie_tmdb", str(int(task_tmdb_id))) in key_set:
                    return True, f"目标媒体库已存在同 TMDB 电影 tmdbid={int(task_tmdb_id)}（电影判重-T1）"

            # Tier 2: 标题 + 年份命中
            cand_movie_keys = [k for k in (sig.get("keys") or ()) if k[0] == "movie_ty"]
            cand_year = sig.get("movie_year")
            if taskname and cand_year:
                tn = _norm_title(taskname)
                if tn and len(tn) >= 2:
                    cand_movie_keys.append(("movie_ty", tn, str(cand_year)))
            for mk in cand_movie_keys:
                if mk in key_set:
                    return True, f"目标媒体库已存在同标题年份电影 {mk[1]} ({mk[2]})（电影判重-T2）"

            # Tier 3: 文件大小 ±1% 退化命中（避免同名异语种重复转存）
            if file_size is not None and int(file_size) >= _MOVIE_SIZE_MIN_BYTES:
                cand_size = int(file_size)
                cand_titles = list(sig.get("movie_titles") or ())
                if taskname:
                    tn = _norm_title(taskname)
                    if tn and len(tn) >= 2 and tn not in cand_titles:
                        cand_titles.append(tn)
                for k in key_set:
                    if not k or k[0] != "movie_size" or len(k) < 2:
                        continue
                    try:
                        lib_size = int(k[1])
                    except (TypeError, ValueError) as exc:
                        logger.debug("跳过非法 movie_size 判重键 %r: %s", k, exc)
                        continue
                    if lib_size < _MOVIE_SIZE_MIN_BYTES:
                        continue
                    if abs(cand_size - lib_size) / lib_size <= _MOVIE_SIZE_TOLERANCE:
                        lib_title_norm = k[2] if len(k) >= 3 else ""
                        if _titles_conflict_same_script(cand_titles, lib_title_norm):
                            continue
                        return True, f"目标媒体库已存在相近体积电影（±1%，{cand_size / (1024 ** 3):.2f} GiB，电影判重-T3）"

    return False, None
