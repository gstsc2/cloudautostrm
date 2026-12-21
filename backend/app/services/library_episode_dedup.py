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

from app.services.media_parser._video_markers import RE_VARIETY_EXTRA, RE_VARIETY_PERIOD
from app.services.media_parser.types import VIDEO_EXTS as _MP_VIDEO_EXTS

_VIDEO_EXTS = _MP_VIDEO_EXTS | frozenset({".strm"})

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


def is_archive_file(filename: str) -> bool:
    base = posixpath.basename(str(filename or "").strip()).lower()
    if not base:
        return False
    if base.endswith((".tar.gz", ".tar.bz2", ".tar.xz")):
        return True
    return os.path.splitext(base)[1].lower() in _ARCHIVE_EXTS


_PROMO_VIDEO_MAX_BYTES = 15 * 1024 * 1024
_PROMO_AD_VIDEO_RE = re.compile(
    r"(?:"
    r"更多(?:电视|剧集|影视|电影|高清|资源|精彩)"
    r"|请访问|下载地址|最新网址|地址发布|扫码进群|关注公众号|微信搜|防失联|广告合作|在线观看"
    r"|(?:https?://|www\.)[a-z0-9\-]+(?:\.[a-z0-9\-]+)+"
    r")",
    re.IGNORECASE,
)
_PROMO_EPISODE_GUARD_RE = re.compile(
    r"(?:(?<![A-Za-z0-9])[Ss]\d{1,2}\s*[.\-_ ]?\s*[Ee][Pp]?\d{1,4}(?!\d)"
    r"|(?<![A-Za-z0-9])[Ee][Pp]\d{1,4}(?!\d)"
    r"|第\s*[0-9一二两三四五六七八九十百零〇]{1,6}\s*[集期话話])",
    re.IGNORECASE,
)


def is_transfer_junk(filename: str, *, allow_archives: bool = False, file_size: int | None = None) -> bool:
    """R2-108 + v3.2.0: 按视频+字幕扩展名白名单过滤非媒体文件，并拦截小体积引流广告短片。"""
    raw_base = posixpath.basename(str(filename or "").strip())
    base = raw_base.lower()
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
    if ext in _VIDEO_EXTS:
        size_int: int | None = None
        if file_size is not None and not isinstance(file_size, bool):
            try:
                size_int = int(file_size)
            except (TypeError, ValueError):
                size_int = None
        # 小体积引流广告视频守卫（如 636KB 的「【更多电视剧集下载请访问 www.DDHDTV.com】.mkv」）：
        # 绝不误杀 >= 15 MiB 的正片或携带显式集号（SxxExx/EPxx/第N集）的视频文件。
        if (size_int is None or size_int < _PROMO_VIDEO_MAX_BYTES) and _PROMO_AD_VIDEO_RE.search(raw_base):
            if not _PROMO_EPISODE_GUARD_RE.search(raw_base):
                if size_int is not None and size_int > 0:
                    return True
                stem_leftover = _PROMO_AD_VIDEO_RE.sub("", os.path.splitext(raw_base)[0])
                stem_leftover = re.sub(r"[\s._\-\[\]()（）【】《》!！?？:：,，/|｜]+", "", stem_leftover)
                if len(stem_leftover) <= 4:
                    return True
        return False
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
    r"(?:(?<=[\s._\-：:第集期话（(\[【])|[0-9一二两三四五六七八九十百零〇][案回]?)([上中下])"
    r"(?=$|[\s._\-：:\(\[（【）)\]】]|(?i:[248]k|\d{3,4}[pi]|uhd|hdr)|沉浸版|版|期|集|篇|部|\.[a-zA-Z0-9]{2,5}$)"
)
_DATE_FULL_RE = re.compile(r"(?<!\d)(20\d{2})[.\-_年/]?([01]\d)[.\-_月/]?([0-3]\d)(?!\d)")
_DATE_SHORT_RE = re.compile(
    r"(?<![A-Za-z0-9第])([01]?\d)([.\-月])([0-3]?\d)(日|期)?(?=$|[\s._\-上中下])"
)
_AUDIO_CHANNEL_LAYOUTS = frozenset({"1.0", "2.0", "2.1", "3.1", "4.0", "4.1", "5.1", "6.1", "7.1", "9.1"})


def _extract_short_date_period(stem: str, *, media_type: str = "") -> str | None:
    """提取综艺短月日期号（如 05.01 / 5月1日 / 10-22），严防 DDP5.1 / TrueHD.7.1 / AAC.2.0 与电影声道误判。"""
    if str(media_type or "").strip().lower() == "movie":
        return None
    from app.services.media_parser._video_markers import (
        RE_VERSION_DECIMAL,
        _RE_AUDIO_CHANNEL_AFTER_CODEC,
        _RE_AUDIO_CHANNEL_SUFFIX,
        _RE_TECH_ZONE_ANCHOR,
        _RE_TRAILING_CHANNEL,
        is_valid_mmdd,
    )

    protected_spans: list[tuple[int, int]] = [m.span() for m in RE_VERSION_DECIMAL.finditer(stem)]
    for m_ac in _RE_AUDIO_CHANNEL_AFTER_CODEC.finditer(stem):
        protected_spans.append(m_ac.span(1))
    for m_as in _RE_AUDIO_CHANNEL_SUFFIX.finditer(stem):
        protected_spans.append(m_as.span(1))
    m_tech = _RE_TECH_ZONE_ANCHOR.search(stem)
    if m_tech is not None:
        for m_ch in _RE_TRAILING_CHANNEL.finditer(stem):
            if m_ch.start(1) >= m_tech.end():
                protected_spans.append(m_ch.span(1))

    for m_ds in _DATE_SHORT_RE.finditer(stem):
        s_pos, e_pos = m_ds.start(), m_ds.end()
        if any(ps <= s_pos and e_pos <= pe for ps, pe in protected_spans):
            continue
        raw_mo, sep, raw_dy, suffix_unit = m_ds.group(1), m_ds.group(2), m_ds.group(3), m_ds.group(4) or ""
        # 点号分隔且无显式「月/日/期」标记时，拦截 5.1 / 7.1 / 2.0 等声道布局与单位数小数
        if sep == "." and not suffix_unit:
            if f"{raw_mo}.{raw_dy}" in _AUDIO_CHANNEL_LAYOUTS:
                continue
            if len(raw_mo) == 1 and len(raw_dy) == 1:
                continue
        mo, dy = int(raw_mo), int(raw_dy)
        if is_valid_mmdd(mo, dy):
            return f"{mo:02d}{dy:02d}"
    return None
_SE_RE = re.compile(r"[Ss](\d{1,2})\s*[.\-_ ]?\s*[Ee][Pp]?(\d{1,4})(?!\d)")
_SE_SLOT_DATE_RE = re.compile(r"[Ss](\d{1,2})\s*[.\-_ ]?\s*[Ee][Pp]?(\d{5,6})(?!\d)")
_CN_PERIOD_RE = RE_VARIETY_PERIOD
_EP_ONLY_RE = re.compile(
    r"(?:(?<![A-Za-z0-9])[Ee][Pp]?(\d{1,4})(?!\d)|第\s*([0-9一二两三四五六七八九十百零〇]{1,6})\s*[集期话話部篇])"
)
_TITLE_BARE_EP_TECH_RE = re.compile(
    r"^(?P<head>.+?)[\s._\-]+0*(?P<ep>\d{2,3})[\s._\-]+"
    r"(?:2160p|1080[pi]|720p|480p|4k|8k|uhd|web[\s._\-]?dl|webrip|bluray|blu-?ray|remux|"
    r"h\.?26[45]|x26[45]|hevc|avc|av1|hdr(?:10\+?)?|dv|dolby|aac|ddp|flac|dts|60fps|10bit)"
    r"(?=$|[\s._\-\[\]()（）【】])",
    re.IGNORECASE,
)
_DIR_SEASON_HINT_RE = re.compile(r"(?:season[\s._\-]*0*(\d{1,2})|(?<![A-Za-z0-9])s0*(\d{1,2})(?![A-Za-z0-9])|第\s*(\d{1,2})\s*季)", re.IGNORECASE)
_BARE_EP_HEAD_TECH_GUARD_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:2160p|1080[pi]|720p|480p|4k|8k|uhd|web[\s._\-]?dl|webrip|bluray|blu-?ray|remux|"
    r"h\.?26[45]|x26[45]|hevc|avc|av1|hdr(?:10\+?)?|dovi|dolby|60fps|120fps|10bit)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_BARE_EP_CODEC_HEAD_RE = re.compile(r"(?:^|[\s._\-])[hx]$", re.IGNORECASE)
_BARE_EP_RES_GUARD = frozenset({480, 576, 720, 1080})


def _norm_title(text: str | None) -> str:
    raw = str(text or "").strip().lower()
    if not raw:
        return ""
    # 去掉括号内年份/补充标记及标点空格（同时剥离方括号与截断残留单边括号）
    raw = re.sub(r"[（(]\s*(?:19|20)\d{2}\s*[）)]", "", raw)
    raw = re.sub(r"[（(][^）)]{0,24}[）)]", "", raw)
    raw = re.sub(r"[\s._\-·:：,，!！?？/\\\[\]【】《》\(\)（）]+", "", raw)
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


def extract_content_version(filename: str) -> str:
    """Read only the version tag used by extract_episode_signature."""
    return _extract_version_and_part(_strip_video_ext(filename))[0]


def _extract_version_and_part(name: str) -> tuple[str, str]:
    stem = _strip_video_ext(name)
    extra = RE_VARIETY_EXTRA.search(stem)
    version = extra[0] if extra else ""
    if not version:
        for tag in _VERSION_TAGS:
            if tag == "幕后" and re.match(r"^幕后(?!制作|采访|花絮|纪录|特辑)[\u4e00-\u9fff]{2,}(?:[. _-]|$)", stem):
                continue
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
            prefix = prefix[:idx].rstrip(" ._-[（(【")
    prefix = re.split(
        r"(?i)(?:2160p|1080p|720p|4k|uhd|hdr|dv|dovi|bluray|remux|web[\-.]?dl|webrip|h\.?26[45]|x26[45]|hevc|aac|dts|atmos)",
        prefix,
        maxsplit=1,
    )[0]
    _add_candidate(prefix)
    # 若同时包含中文与英文，分别提取独立中文段（防将英文续集号如 Ne.Zha.2 误拼到中文片名后）与英文段
    for cjk_seg in re.findall(r"[\u4e00-\u9fff][\u4e00-\u9fff0-9]*", prefix):
        _add_candidate(cjk_seg)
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


def extract_episode_signature(
    filename: str,
    *,
    full_path: str = "",
    task_tmdb_title: str = "",
    media_type: str = "",
) -> dict[str, Any]:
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
    m_cn_period = _CN_PERIOD_RE.search(stem)
    cn_period_num: int | None = None
    if m_cn_period:
        from app.services.media_parser.normalizers import parse_cn_number

        parsed_cn_p = parse_cn_number(m_cn_period.group(1))
        if parsed_cn_p is not None and 1 <= int(parsed_cn_p) <= 999:
            cn_period_num = int(parsed_cn_p)

    if m_se:
        season = int(m_se.group(1))
        se_ep = int(m_se.group(2))
        # 综艺 per_file / slot 库文件名（如 `后会友期.S01E15.第4期.上.mp4`、`S01E0420.第4期.沉浸版.上.mp4`）：
        # Emby 展示序号 SxxEyy 与显式中文期号「第N期」并存且不等时，以真实期号为主建键，避免漏判重与跨期误撞
        episode = cn_period_num if (cn_period_num is not None and cn_period_num != se_ep) else se_ep
    else:
        m_slot_date = _SE_SLOT_DATE_RE.search(stem)
        if m_slot_date:
            slot_s = int(m_slot_date.group(1))
            raw_slot = int(m_slot_date.group(2))
            slot_base = raw_slot // 100
            slot_offset = raw_slot % 100
            slot_mm = slot_base // 100
            slot_dd = slot_base % 100
            if 1 <= slot_mm <= 12 and 1 <= slot_dd <= 31 and 1 <= slot_offset <= 89:
                season = slot_s
                period = f"{slot_mm:02d}{slot_dd:02d}"
            if cn_period_num is not None:
                season = slot_s
                episode = cn_period_num
        elif cn_period_num is not None:
            explicit_season = re.search(r"(?i)(?<![a-z])S(\d{1,3})(?!\d)|第\s*(\d{1,3})\s*季", stem)
            season = int(explicit_season[1] or explicit_season[2]) if explicit_season else 1
            episode = cn_period_num
        else:
            m_ep = _EP_ONLY_RE.search(stem)
            if m_ep:
                ep_str = m_ep.group(1) or m_ep.group(2)
                if ep_str:
                    from app.services.media_parser.normalizers import parse_cn_number

                    ep_num = parse_cn_number(ep_str)
                    if ep_num is not None and ep_num > 0:
                        season = 1
                        episode = int(ep_num)

    m_df = _DATE_FULL_RE.search(stem)
    if m_df:
        yr, mo, dy = int(m_df.group(1)), int(m_df.group(2)), int(m_df.group(3))
        if 1 <= mo <= 12 and 1 <= dy <= 31:
            period = f"{yr:04d}{mo:02d}{dy:02d}"
    else:
        short_p = _extract_short_date_period(stem, media_type=media_type)
        if short_p:
            period = short_p

    # 若正则未抽到集号，回退到统一槽位引擎（含拼音首字母/剧集子目录纯数字）+ identify.parse_media_name
    if season is None and episode is None and period is None:
        try:
            from app.services.drama_episode_slot import resolve_unified_episode_slot

            slot = resolve_unified_episode_slot(
                raw,
                full_path=full_path,
                task_tmdb_title=task_tmdb_title,
                media_type=media_type,
            )
            if slot.media_type != "movie" and slot.ep_span and "-" not in slot.ep_span and slot.ep_span.isdigit():
                season = int(slot.season) if slot.season is not None else 1
                episode = int(slot.ep_span)
        except Exception as exc:
            logger.debug("resolve_unified_episode_slot 解析集号失败 raw=%r err=%s", raw, exc)
    if season is None and episode is None and period is None:
        try:
            parsed = identify.parse_media_name(raw)
            if parsed.episode is not None:
                season = int(parsed.season) if parsed.season is not None else 1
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

    # 兜底：`剧名.08.1080p.mp4`（片名 + 分隔符 + 2-3 位纯数字 + 明确画质/编码技术词，严守电影/年份与 H.265/H.264 零误拆）
    if season is None and episode is None and period is None and str(media_type or "").strip().lower() != "movie":
        m_bare = _TITLE_BARE_EP_TECH_RE.match(stem)
        if m_bare:
            head_part = m_bare.group("head").strip()
            ep_val = int(m_bare.group("ep"))
            is_codec_or_post_tech = (
                bool(_BARE_EP_HEAD_TECH_GUARD_RE.search(head_part))
                or (ep_val in (264, 265) and bool(_BARE_EP_CODEC_HEAD_RE.search(head_part)))
            )
            dir_s_match = _DIR_SEASON_HINT_RE.search(str(full_path or ""))
            is_tv_ctx = (
                bool(_CJK_RE.search(head_part))
                or str(media_type or "").strip().lower() == "tv"
                or dir_s_match is not None
            )
            if (not is_codec_or_post_tech) and is_tv_ctx and 1 <= ep_val <= 999 and ep_val not in _BARE_EP_RES_GUARD:
                if dir_s_match:
                    g_s = dir_s_match.group(1) or dir_s_match.group(2) or dir_s_match.group(3)
                    season = int(g_s) if g_s and g_s.isdigit() else 1
                else:
                    season = 1
                episode = ep_val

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


def collect_planned_video_archive_guard(
    video_items: Iterable[tuple[str, str]],
    *,
    task_tmdb_title: str = "",
    media_type: str = "",
) -> tuple[set[tuple[str, ...]], set[str]]:
    """收集同一分享待转存视频的集/期签名与规整文件名，用于剔除同集伴生重复压缩包。"""
    planned_keys: set[tuple[str, ...]] = set()
    planned_stems: set[str] = set()
    for name, full_path in video_items:
        stem = _strip_video_ext(name).strip().lower()
        if stem:
            planned_stems.add(stem)
        sig = extract_episode_signature(
            name,
            full_path=full_path,
            task_tmdb_title=task_tmdb_title,
            media_type=media_type,
        )
        for k in sig.get("keys") or ():
            if k and k[0] in ("se", "period", "period_md"):
                planned_keys.add(k)
    return planned_keys, planned_stems


def is_archive_covered_by_planned_videos(
    archive_name: str,
    *,
    planned_keys: set[tuple[str, ...]],
    planned_stems: set[str],
    full_path: str = "",
    task_tmdb_title: str = "",
    media_type: str = "",
) -> bool:
    """当分享中同时存在某集的直出视频与 .zip/.rar/.7z 同伴时，判定该压缩包是否已被视频覆盖。"""
    if not is_archive_file(archive_name):
        return False
    stem = _strip_video_ext(archive_name).strip().lower()
    if stem and stem in planned_stems:
        return True
    if not planned_keys:
        return False
    sig = extract_episode_signature(
        archive_name,
        full_path=full_path,
        task_tmdb_title=task_tmdb_title,
        media_type=media_type,
    )
    for k in sig.get("keys") or ():
        if k and k[0] in ("se", "period", "period_md") and k in planned_keys:
            return True
    return False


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
    task_uid: str | None = None,
    savepath: str | None = None,
) -> set[tuple[str, ...]]:
    """F-078 + R2-125 + WP-3A: 从目标网盘 lsdir 缓存（含 SyncTaskDramaLink 关联目标盘/本地目录）、本地 .nfo 与已整理台账收集判重签名。"""
    from app.services.library_episode_dedup_targets import (
        collect_lsdir_scan_stats,
        resolve_dedup_scan_targets,
        scan_local_target_dirs_episodes,
        scan_lsdir_cache_for_episodes,
        scan_monitor_records_for_episodes,
        scan_sync_snapshots_for_episodes,
    )
    from app.services.monitor_organize.redundant import get_effective_custom_redundant_roots_map

    work_tokens: list[str] = []
    for raw_name in (taskname, tmdb_series_title):
        t = _norm_title(raw_name)
        if t and len(t) >= 2 and t not in work_tokens:
            work_tokens.append(t)
    if not work_tokens and not tmdb_id:
        return set()

    existing_keys: set[tuple[str, ...]] = set()
    is_movie_hint = str(media_type or "").strip().lower() == "movie"
    try:
        nfo_keys = _collect_local_nfo_movie_keys(db, strm_root_dirs=strm_root_dirs)
        if tmdb_id and int(tmdb_id) > 0:
            target_tid_key = ("movie_tmdb", str(int(tmdb_id)))
            if target_tid_key in nfo_keys:
                existing_keys.add(target_tid_key)
        for k in nfo_keys:
            if k[0] == "movie_ty" and (is_movie_hint or any(wt in k[1] or k[1] in wt for wt in work_tokens)):
                existing_keys.add(k)
    except Exception as exc:
        logger.debug("扫描本地电影 NFO 判重签名失败: %s", exc)

    custom_redundant_by_acc = get_effective_custom_redundant_roots_map(db)
    targets = resolve_dedup_scan_targets(
        db, account_name=account_name, account_names=account_names, task_uid=task_uid, taskname=taskname, savepath=savepath
    )
    accounts_with_cache: set[int] = set()
    cached_paths_by_acc: dict[int, set[str]] = {}
    latest_cache_scan_by_acc: dict[int, datetime] = {}
    try:
        accounts_with_cache, cached_paths_by_acc, latest_cache_scan_by_acc = collect_lsdir_scan_stats(
            db, targets.acc_ids, _ensure_utc_dt
        )
        scan_lsdir_cache_for_episodes(
            db,
            acc_ids=targets.acc_ids,
            custom_redundant_by_acc=custom_redundant_by_acc,
            cached_paths_by_acc=cached_paths_by_acc,
            work_tokens=work_tokens,
            is_movie_hint=is_movie_hint,
            existing_keys=existing_keys,
            video_exts=_VIDEO_EXTS,
            movie_size_min_bytes=_MOVIE_SIZE_MIN_BYTES,
            is_excluded_path=_is_excluded_library_path,
            path_matches_work=_path_matches_work,
            extract_sig=extract_episode_signature,
        )
    except Exception as exc:
        logger.debug("收集 lsdir 缓存已入库集号失败: %s", exc)

    if targets.local_target_dirs:
        try:
            scan_local_target_dirs_episodes(
                targets.local_target_dirs, work_tokens=work_tokens, is_movie_hint=is_movie_hint, existing_keys=existing_keys,
                video_exts=_VIDEO_EXTS, movie_size_min_bytes=_MOVIE_SIZE_MIN_BYTES,
                path_matches_work=_path_matches_work, extract_sig=extract_episode_signature,
            )
        except Exception as exc:
            logger.debug("扫描关联同步本地目标目录集号失败: %s", exc)
    if targets.linked_sync_tasks:
        try:
            scan_sync_snapshots_for_episodes(
                db, targets=targets, work_tokens=work_tokens, is_movie_hint=is_movie_hint, existing_keys=existing_keys,
                video_exts=_VIDEO_EXTS, movie_size_min_bytes=_MOVIE_SIZE_MIN_BYTES,
                path_matches_work=_path_matches_work, extract_sig=extract_episode_signature,
            )
        except Exception as exc:
            logger.debug("扫描关联同步目标快照集号失败: %s", exc)

    try:
        scan_monitor_records_for_episodes(
            db,
            targets=targets,
            account_name=account_name,
            custom_redundant_by_acc=custom_redundant_by_acc,
            accounts_with_cache=accounts_with_cache,
            cached_paths_by_acc=cached_paths_by_acc,
            latest_cache_scan_by_acc=latest_cache_scan_by_acc,
            work_tokens=work_tokens,
            tmdb_id=tmdb_id,
            is_movie_hint=is_movie_hint,
            existing_keys=existing_keys,
            movie_size_min_bytes=_MOVIE_SIZE_MIN_BYTES,
            is_excluded_path=_is_excluded_library_path,
            path_matches_work=_path_matches_work,
            norm_title=_norm_title,
            extract_sig=extract_episode_signature,
            extract_ver_part=_extract_version_and_part,
        )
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
    task_uid: str | None = None,
    savepath: str | None = None,
) -> dict[str, list[ExistingEpisodeMeta]]:
    """v2.59.0 Stage 2 + WP-3A: 从 lsdir_cache、关联同步目标与 MonitorFileRecord 收集带画质/体积/入库时间的库内集数元数据。"""
    from app.services.library_episode_dedup_targets import (
        collect_lsdir_scan_stats,
        resolve_dedup_scan_targets,
        scan_local_target_dirs_detailed,
        scan_lsdir_cache_for_detailed,
        scan_monitor_records_for_detailed,
        scan_sync_snapshots_for_detailed,
    )
    from app.services.monitor_organize.redundant import get_effective_custom_redundant_roots_map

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

    custom_redundant_by_acc = get_effective_custom_redundant_roots_map(db)
    targets = resolve_dedup_scan_targets(
        db, account_name=account_name, account_names=account_names, task_uid=task_uid, taskname=taskname, savepath=savepath
    )
    accounts_with_cache: set[int] = set()
    cached_paths_by_acc: dict[int, set[str]] = {}
    latest_cache_scan_by_acc: dict[int, datetime] = {}
    try:
        accounts_with_cache, cached_paths_by_acc, latest_cache_scan_by_acc = collect_lsdir_scan_stats(
            db, targets.acc_ids, _ensure_utc_dt
        )
        scan_lsdir_cache_for_detailed(
            db,
            targets=targets,
            custom_redundant_by_acc=custom_redundant_by_acc,
            cached_paths_by_acc=cached_paths_by_acc,
            work_tokens=work_tokens,
            is_movie_hint=is_movie_hint,
            eff_media_type=eff_media_type,
            taskname=taskname,
            video_exts=_VIDEO_EXTS,
            is_excluded_path=_is_excluded_library_path,
            path_matches_work=_path_matches_work,
            extract_sig=extract_episode_signature,
            ensure_utc_dt=_ensure_utc_dt,
            add_meta=_add_meta,
            meta_cls=ExistingEpisodeMeta,
        )
    except Exception as exc:
        logger.debug("收集 lsdir 缓存详细集数元数据失败: %s", exc)

    if targets.local_target_dirs:
        try:
            scan_local_target_dirs_detailed(
                targets.local_target_dirs, work_tokens=work_tokens, is_movie_hint=is_movie_hint, eff_media_type=eff_media_type,
                taskname=taskname, video_exts=_VIDEO_EXTS, path_matches_work=_path_matches_work,
                extract_sig=extract_episode_signature, add_meta=_add_meta, meta_cls=ExistingEpisodeMeta,
            )
        except Exception as exc:
            logger.debug("扫描关联同步本地目标目录详细元数据失败: %s", exc)
    if targets.linked_sync_tasks:
        try:
            scan_sync_snapshots_for_detailed(
                db, targets=targets, work_tokens=work_tokens, is_movie_hint=is_movie_hint, eff_media_type=eff_media_type,
                taskname=taskname, video_exts=_VIDEO_EXTS, path_matches_work=_path_matches_work,
                extract_sig=extract_episode_signature, add_meta=_add_meta, meta_cls=ExistingEpisodeMeta,
            )
        except Exception as exc:
            logger.debug("扫描关联同步目标快照详细元数据失败: %s", exc)

    try:
        scan_monitor_records_for_detailed(
            db,
            targets=targets,
            account_name=account_name,
            custom_redundant_by_acc=custom_redundant_by_acc,
            accounts_with_cache=accounts_with_cache,
            cached_paths_by_acc=cached_paths_by_acc,
            latest_cache_scan_by_acc=latest_cache_scan_by_acc,
            work_tokens=work_tokens,
            tmdb_id=tmdb_id,
            is_movie_hint=is_movie_hint,
            taskname=taskname,
            video_exts=_VIDEO_EXTS,
            is_excluded_path=_is_excluded_library_path,
            path_matches_work=_path_matches_work,
            extract_ver_part=_extract_version_and_part,
            ensure_utc_dt=_ensure_utc_dt,
            index_by_acc_path=index_by_acc_path,
            result=result,
            add_meta=_add_meta,
            meta_cls=ExistingEpisodeMeta,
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
    full_path: str = "",
    task_tmdb_title: str | None = None,
) -> tuple[bool, str | None]:
    """判断单个待转存文件是否应被 F-078 按集/期判重、R2-125 电影三级判重或 only_after_episode 跳过。"""
    ext = os.path.splitext(str(filename or ""))[1].lower()
    if ext and ext not in _VIDEO_EXTS and ext not in _ARCHIVE_EXTS:
        return False, None

    sig = extract_episode_signature(
        filename,
        full_path=full_path,
        task_tmdb_title=str(task_tmdb_title or taskname or ""),
        media_type=str(media_type or ""),
    )
    season = sig.get("season")
    episode = sig.get("episode")
    period = sig.get("period")

    # 1. only_after_episode / only_after_season 守卫（M-4: 支持仅填季号 S 按起点 (S, 0) 跳过 < S 整季）
    has_ep_cutoff = only_after_episode is not None and int(only_after_episode) > 0
    has_sn_cutoff = only_after_season is not None and int(only_after_season) > 0
    if (has_ep_cutoff or has_sn_cutoff) and episode is not None:
        cutoff_ep = int(only_after_episode) if has_ep_cutoff else 0
        cur_s = 1 if season is None else int(season)
        if has_sn_cutoff:
            cutoff_s = int(only_after_season)
            if (cur_s, int(episode)) <= (cutoff_s, cutoff_ep):
                return True, f"集号 S{cur_s:02d}E{int(episode):02d} <= 设定起点 S{cutoff_s:02d}E{cutoff_ep:02d}（only_after_season）"
        elif int(episode) <= cutoff_ep:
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
