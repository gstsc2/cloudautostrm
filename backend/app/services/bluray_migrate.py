"""v2.56.0 (B-2): 网盘蓝光原盘（BDMV 文件夹 / .iso 镜像）自动识别与一键迁移至蓝光原盘目录引擎。

设计要点与安全红线：
1. 扫描 100% 基于本地 `DriveAccountLsdirCache`（主键游标分页，零云盘 API 调用，零拆散 BDMV 内部 .m2ts）：
   - `bdmv_dir`：定位 `BDMV` 子目录的直接父目录作为完整原盘作品根，汇总其下全部文件体积与文件数，整文件夹原子移动；
   - `iso_dir` / `iso_file`：定位 `>= min_iso_size_mb`（默认 1024 MiB）的 `.iso` 蓝光镜像；仅当 `.iso` 独占非分类作品文件夹时整文件夹迁移（保留同目录 NFO/海报/字幕），若与其他电影混放在同一大类目录（如 `/电影`、`/Movies` 或含多个不同视频）下则自动降级为仅移动该 `.iso` 至 `<target_dir>/<片名文件夹>/`，绝不误搬整个大类目录！
2. 强安全防误搬守卫：
   - 严禁迁移 `/`、受保护系统根目录、分类根目录、`scan_root` 本身，以及已处于目标蓝光目录 `target_dir` 下的条目（天然幂等）；
   - 目标目录禁止为空、禁止 `/`、禁止 `..`、禁止嵌套位于待搬源目录之下；
   - 默认冲突策略 `skip`（目标目录已存在同名文件夹或文件直接跳过，绝不覆盖）；
   - 仅对 `AdapterFactory.supports_move(drive_type) == True` 的网盘执行云端移动（115 / 夸克 / UC / 阿里 / 天翼），其余网盘预览透明标注「暂不支持云端移动」绝不伪造成功；
3. 移动落盘后经 `applier.verify_move_landed()` 校验真实落盘，立刻迁移 `lsdir_cache` 路径（含后代子树），调用 `apply_incremental_strm_ops(op="move")` 同步更新旧/新 `.strm` 并局部刷新 Emby/Jellyfin。
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import logging
import os
import posixpath
import re
import threading
import time
from typing import Any
import uuid

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.core.errors import bad_request, not_found
from app.core.net_safety import humanize_adapter_error
from app.db.session import SessionLocal
from app.extensions.adapters.adapter_factory import AdapterFactory
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.services import operation_logs
from app.services.account_write_coordinator import acquire_account_write, normalize_account_key
from app.services.background_jobs import JobContext, background_job_manager
from app.services.cache_freshness_coordinator import notify_mutation
from app.services.dl302_strm import is_staging_path
from app.services.dl302_strm_parts.incremental_ops import IncrementalStrmOp, apply_incremental_strm_ops
from app.services.drive_account_lsdir_cache import (
    _escape_like,
    _normalize_parent_path,
    compact_lsdir_cache_fid,
    relocate_lsdir_cache_entry,
)
from app.services.media_parser.types import VIDEO_EXTS as _VIDEO_EXTS
from app.services.monitor_organize import applier

logger = logging.getLogger(__name__)
_SIDECAR_EXTS: frozenset[str] = frozenset(
    {
        ".nfo", ".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tbn",
        ".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".sup", ".txt", ".json",
    }
)
_REMUX_VIDEO_EXTS: frozenset[str] = frozenset({".mkv", ".mp4", ".ts", ".m2ts"})
_BDMV_PROTECTED_SEGMENTS: frozenset[str] = frozenset({"bdmv", "certificate"})
_MIN_EXEC_ISO_BYTES = 50 * 1024 * 1024  # 50 MiB（与扫描下限 min_iso_size_mb ge=50 一致）
_MIN_EXEC_REMUX_VIDEO_BYTES = 1 * 1024 * 1024 * 1024  # 1 GiB（与扫描下限 min_video_size_gb ge=1 一致）
_SPLIT_SUBTITLE_EXTS: frozenset[str] = frozenset({".srt", ".ass", ".ssa", ".vtt", ".sup", ".sub", ".idx"})
_SPLIT_SIDECAR_EXTS: frozenset[str] = _SPLIT_SUBTITLE_EXTS | frozenset({".nfo"})
_GENERIC_SHARED_SIDECAR_NAMES: frozenset[str] = frozenset(
    {"movie.nfo", "tvshow.nfo", "poster.jpg", "poster.png", "fanart.jpg", "fanart.png", "folder.jpg", "backdrop.jpg", "clearlogo.png"}
)
_SUB_VERSION_NOISE_RE = re.compile(
    r"^(?:1080p|2160p|720p|480p|4k|8k|uhd|web[-_]?dl|webrip|bluray|blu[-_]?ray|remux|bdremux|"
    r"hdr\d*|dv|dovi|hdtv|hdrip|dvdrip|x264|x265|h264|h265|hevc|avc|10bit|8bit|aac|dts|atmos|truehd|ddp|ac3|"
    r"原盘|国配|高码|重制|加长|导剪|directors?|extended|unrated|imax)$",
    re.IGNORECASE,
)
_SUB_LANG_TAG_RE = re.compile(
    r"^(?:"
    r"zh|chi|chs|cht|zho|cmn|yue|sc|tc|gb|big5|cn|tw|hk|"
    r"en|eng|ja|jp|jpn|ko|kor|fr|fre|fra|de|ger|deu|es|spa|ru|rus|it|ita|pt|por|"
    r"ar|ara|th|tha|vi|vie|id|ind|ms|msa|nl|nld|pl|pol|tr|tur|uk|ukr|hi|und|"
    r"(?:zh|en|pt|es|fr)[-_](?:cn|tw|hk|hans|hant|us|gb|br|mx|ca)|"
    r"(?:chs|cht|sc|tc|zh|chi)[&_+-](?:en|eng|jp|jpn|chs|cht)|"
    r"default|forced|sdh|cc|sub|subs|commentary|track\d{1,2}|\d{1,2}|"
    r"(?:简体?|繁体?|中文?|中字|英[文语]?|日[文语]?|韩[文语]?|双[语字]|特效|外挂|官方|官译|内封|精校|字幕|国语|粤语|评论|默认|强制)+"
    r")$",
    re.IGNORECASE,
)
DEFAULT_REMUX_VIDEO_KEYWORDS = "Remux,BDRemux,BluRay,Blu-Ray,UHD,蓝光原盘,4K原盘,原盘"
_TV_PATH_DIR_NAMES: frozenset[str] = frozenset(
    {
        "电视剧", "剧集", "综艺", "动漫", "国漫", "日番", "韩剧", "美剧", "欧美剧",
        "国产剧", "港台剧", "日剧", "英剧", "tv", "shows", "series", "anime", "tvshows", "tv shows", "drama",
    }
)
_TV_SEASON_SEG_RE = re.compile(r"^(?:season\s*\d+|s\d{1,2}|第\s*\d+\s*季|specials)$", re.IGNORECASE)
_TV_EPISODE_NAME_RE = re.compile(
    r"(?:^|[\s._\-\[\(（【])(?:s\d{1,2}e\d{1,3}|e\d{2,3}|ep\d{1,3}|\d{1,2}x\d{2}|season[\s._-]?\d+)(?:$|[\s._\-\]\)）】])|第\s*\d+\s*[集话期]",
    re.IGNORECASE,
)
_WEB_RIP_NOISE_RE = re.compile(
    r"(?:^|[\s._\-\[\(（【])(?:web[\s._-]?dl|webrip|hdtv|hdrip|dvdrip|cam|tc|tsrip)(?:$|[\s._\-\]\)）】])",
    re.IGNORECASE,
)
_STRONG_DISC_RE = re.compile(r"remux|bdremux|原盘", re.IGNORECASE)
_DISC_SUBDIR_RE = re.compile(
    r"^(?:disc|disk|cd|bd|part|vol|volume)[\s._-]*\d+$|^第?\s*\d+\s*[碟盘]$",
    re.IGNORECASE,
)
_WORD_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]+|[a-z0-9]+", re.IGNORECASE)
_ISO_NOISE_TOKENS: frozenset[str] = frozenset(
    {
        "1080p", "2160p", "720p", "4k", "8k", "uhd", "bluray", "blu", "ray",
        "remux", "iso", "hdr", "hdr10", "dv", "dovi", "atmos", "truehd",
        "dts", "hd", "ma", "x264", "x265", "hevc", "avc", "bdmv", "disc",
        "disk", "cd", "bd", "10bit", "8bit", "web", "dl", "rip", "bdrip",
    }
)
_EXCLUDED_TOP_SEGMENTS: frozenset[str] = frozenset({"_回收", "冗余", ".trash"})
_PROTECTED_CATEGORY_NAMES: frozenset[str] = frozenset(
    {
        "媒体库", "影视", "影音", "资源", "电影", "华语电影", "外语电影", "欧美电影", "日韩电影",
        "国产电影", "港台电影", "动画电影", "4k电影", "4k", "remux", "蓝光原盘", "蓝光", "原盘",
        "电视剧", "剧集", "动漫", "综艺", "纪录片", "emby", "jellyfin", "plex", "media", "library",
        "video", "videos", "movie", "movies", "film", "films", "tv", "shows", "series", "bluray",
        "bdmv", "uhd", "iso", "转存目录", "离线下载", "来自：分享",
    }
)

_BATCH_CURSOR_SIZE = 5000
_MAX_RETAINED_JOBS = 12
_JOBS_LOCK = threading.Lock()
_JOBS: dict[str, dict[str, Any]] = {}
_CANCEL_EVENTS: dict[str, threading.Event] = {}


def _now_utc_z() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _norm_cloud_path(raw: str | None) -> str:
    return _normalize_parent_path(raw)


def _validate_target_dir(raw: str | None) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    if not text:
        raise bad_request("VALIDATION_ERROR", "请填写目标蓝光原盘目录路径（例如 /媒体库/蓝光原盘）")
    if "\x00" in text or any(seg == ".." for seg in text.split("/") if seg):
        raise bad_request("BLURAY_TARGET_INVALID", "目标蓝光目录包含非法字符或路径穿越段")
    norm = _norm_cloud_path(text)
    if norm == "/":
        raise bad_request("BLURAY_TARGET_INVALID", "目标蓝光目录不能为网盘根目录 /")
    top = norm.strip("/").split("/", 1)[0].lower()
    if top in _EXCLUDED_TOP_SEGMENTS:
        raise bad_request("BLURAY_TARGET_INVALID", f"目标蓝光目录不能位于受保护目录 /{top}")
    return norm


def _is_same_or_under(path: str, prefix: str) -> bool:
    p = _norm_cloud_path(path).lower()
    pref = _norm_cloud_path(prefix).lower()
    if pref == "/":
        return True
    return p == pref or p.startswith(pref + "/")


def _is_protected_or_category_dir(dir_path: str, *, scan_root: str) -> bool:
    norm = _norm_cloud_path(dir_path)
    if norm == "/":
        return True
    if _norm_cloud_path(scan_root) != "/" and norm.lower() == _norm_cloud_path(scan_root).lower():
        return True
    parts = [p for p in norm.strip("/").split("/") if p]
    if len(parts) <= 1:
        return True
    base_low = parts[-1].lower()
    if base_low in _PROTECTED_CATEGORY_NAMES:
        return True
    return False


def _is_excluded_path(path: str) -> bool:
    norm = _norm_cloud_path(path)
    if is_staging_path(norm):
        return True
    parts = [p.lower() for p in norm.strip("/").split("/") if p]
    if not parts:
        return True
    return parts[0] in _EXCLUDED_TOP_SEGMENTS


def _is_disc_subdir_name(name: str) -> bool:
    return bool(_DISC_SUBDIR_RE.match(str(name or "").strip()))


def _parse_video_keywords(raw: str | None) -> list[str]:
    text = str(raw or "").strip()
    if not text:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[,，;；、\n\r]+", text):
        kw = part.strip()
        low = kw.lower()
        if kw and low not in seen:
            seen.add(low)
            out.append(kw)
    return out


def _is_tv_episode_path_or_name(full_path: str, file_name: str) -> bool:
    """只针对电影：过滤剧集目录与含季集编号的文件名。"""
    norm = _norm_cloud_path(full_path)
    parent = _norm_cloud_path(posixpath.dirname(norm) or "/")
    for seg in parent.strip("/").split("/"):
        seg_clean = seg.strip()
        if not seg_clean:
            continue
        if seg_clean.lower() in _TV_PATH_DIR_NAMES or _TV_SEASON_SEG_RE.match(seg_clean):
            return True
    return bool(_TV_EPISODE_NAME_RE.search(str(file_name or "")))


def _is_inside_bdmv_tree(full_path: str) -> bool:
    """B-01: 严禁拆散 BDMV/CERTIFICATE 原盘内部任意文件或子目录（如 .../BDMV/STREAM/00001.m2ts）。"""
    norm = _norm_cloud_path(full_path)
    parts = [p.strip().lower() for p in norm.strip("/").split("/") if p.strip()]
    return any(seg in _BDMV_PROTECTED_SEGMENTS for seg in parts)


def _match_remux_movie_video(
    full_path: str,
    file_name: str,
    size_bytes: int,
    *,
    min_bytes: int,
    keywords: list[str],
) -> tuple[bool, str]:
    if _is_inside_bdmv_tree(full_path):
        return False, ""
    ext = posixpath.splitext(str(file_name or "").strip().lower())[1]
    if ext not in _REMUX_VIDEO_EXTS:
        return False, ""
    if int(size_bytes or 0) < min_bytes:
        return False, ""
    if _is_tv_episode_path_or_name(full_path, file_name):
        return False, ""
    if not keywords:
        return True, f">={round(min_bytes / (1024 ** 3), 1)}GB"
    fname_low = str(file_name or "").strip().lower()
    for kw in keywords:
        kw_low = kw.lower()
        if kw_low not in fname_low:
            continue
        # 避免 2160p.UHD.WEB-DL 误命中 UHD/BluRay（除非文件名含 Remux/原盘 或用户显式指定该词）
        if (
            _WEB_RIP_NOISE_RE.search(fname_low)
            and not _STRONG_DISC_RE.search(fname_low)
            and kw_low not in {"web-dl", "webdl", "webrip", "hdtv"}
        ):
            continue
        return True, kw
    return False, ""


def _is_valid_subtitle_suffix(suffix: str) -> bool:
    tokens = [tok.strip() for tok in suffix.split(".") if tok.strip()]
    if not tokens or len(tokens) > 4:
        return False
    for tok in tokens:
        if _SUB_VERSION_NOISE_RE.match(tok):
            return False
        if not _SUB_LANG_TAG_RE.match(tok):
            return False
    return True


def _is_matching_sidecar_for_video(
    video_name: str,
    sidecar_name: str,
    *,
    sibling_video_names: list[str] | tuple[str, ...] | set[str] = (),
) -> bool:
    """M-01: 仅匹配目标电影专属外挂字幕或精确同名 .nfo；绝不碰图片/海报（含 <片名>-poster.jpg）或兄弟版本字幕。"""
    vid_low = str(video_name or "").strip().lower()
    stem = posixpath.splitext(vid_low)[0].strip()
    sc = str(sidecar_name or "").strip().lower()
    if len(stem) < 2 or not sc or sc == vid_low:
        return False
    if sc in _GENERIC_SHARED_SIDECAR_NAMES:
        return False
    sc_stem, sc_ext = posixpath.splitext(sc)
    if sc_ext not in _SPLIT_SIDECAR_EXTS:
        return False
    # .nfo 仅允许完全同名 <video_stem>.nfo
    if sc_ext == ".nfo":
        return sc_stem == stem
    # 外挂字幕：完全同名 <stem>.<ext> 或 <stem>.<语言/轨道标签>.<ext>（严禁 '-' 匹配，严禁跨版本偷兄弟字幕）
    if sc_stem == stem:
        return True
    if not sc_stem.startswith(f"{stem}."):
        return False
    for sib in sibling_video_names:
        sib_stem = posixpath.splitext(str(sib or "").strip().lower())[0].strip()
        if not sib_stem or sib_stem == stem or len(sib_stem) <= len(stem):
            continue
        if sc_stem == sib_stem or sc_stem.startswith(f"{sib_stem}."):
            return False
    suffix = sc_stem[len(stem) + 1 :]
    return _is_valid_subtitle_suffix(suffix)


def _resolve_split_dest_parent(
    eff_target: str,
    *,
    parent_dir: str,
    parent_name: str,
    file_name: str,
    scan_root: str,
) -> str:
    """多版本电影目录分离时保留原作品文件夹名（如 终结者 (2026)）；大类散落文件按去扩展名建文件夹。"""
    clean_pdir_name = str(parent_name or posixpath.basename(parent_dir)).strip()
    if (
        clean_pdir_name
        and not _is_protected_or_category_dir(parent_dir, scan_root=scan_root)
        and not _is_generic_category_dir_name(clean_pdir_name)
    ):
        return f"{eff_target}/{clean_pdir_name}"
    stem = posixpath.splitext(str(file_name or "").strip())[0].strip() or str(file_name or "").strip()
    return f"{eff_target}/{stem}"


def _extract_title_match_tokens(raw: str) -> tuple[str, set[str]]:
    text = str(raw or "").strip().lower()
    raw_tokens = _WORD_TOKEN_RE.findall(text)
    meaningful = {
        tok
        for tok in raw_tokens
        if tok not in _ISO_NOISE_TOKENS and not (tok.isdigit() and len(tok) == 4 and 1900 <= int(tok) <= 2099)
    }
    compact = "".join(tok for tok in raw_tokens if tok not in _ISO_NOISE_TOKENS)
    return compact, meaningful


_YEAR_TOKEN_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
_PAREN_WORK_YEAR_RE = re.compile(r"^\s*(?P<title>.+?)\s*[\(\[（【]\s*(?P<year>(?:19|20)\d{2})\s*[\)\]）】]")
_GENERIC_CATEGORY_WORDS = frozenset(
    {
        "电影",
        "影片",
        "影集",
        "剧集",
        "电视剧",
        "动漫",
        "动画",
        "综艺",
        "纪录片",
        "原盘",
        "蓝光",
        "蓝光原盘",
        "合集",
        "收藏",
        "珍藏",
        "私人珍藏",
        "媒体库",
        "资源",
        "下载",
        "离线",
        "转存",
        "归档",
        "华语电影",
        "欧美电影",
        "外语电影",
        "日韩电影",
        "动作电影",
        "科幻电影",
        "movies",
        "movie",
        "films",
        "film",
        "collection",
        "collections",
        "bluray",
        "bdmv",
        "iso",
        "media",
        "videos",
        "video",
        "downloads",
        "archive",
    }
)


def _is_generic_category_dir_name(dir_name: str) -> bool:
    cleaned = re.sub(r"(?:19|20)\d{2}\s*年?", "", str(dir_name or "")).strip()
    cleaned_alnum = re.sub(r"[\s._\-()（）\[\]【】]+", "", cleaned).lower()
    if not cleaned_alnum:
        return True
    if cleaned_alnum in _GENERIC_CATEGORY_WORDS:
        return True
    if re.fullmatch(r"(?:年)?(?:电影|影片|剧集|电视剧|动漫|综艺|原盘|合集|收藏|珍藏|蓝光)+", cleaned_alnum):
        return True
    return False


def _dir_name_matches_iso_stem(dir_name: str, iso_name: str) -> bool:
    """M-23 / P1-R10: 单 ISO 整目录迁移严格守卫：拒绝泛分类/年份桶目录（如 2024年电影），要求片名匹配或规范中英双语作品(年份)格式。"""
    if _is_generic_category_dir_name(dir_name):
        return False
    stem = posixpath.splitext(str(iso_name or "").strip())[0]
    d_compact, d_tokens = _extract_title_match_tokens(dir_name)
    s_compact, s_tokens = _extract_title_match_tokens(stem)
    if not d_compact or not s_compact:
        return False
    if d_compact == s_compact:
        return True
    if len(d_compact) >= 2 and (d_compact in s_compact or s_compact in d_compact):
        return True
    overlap = d_tokens & s_tokens
    if any(len(tok) >= 2 for tok in overlap):
        return True
    # 仅对规范作品目录「非泛化中文片名 (YYYY)」兼容英文 ISO（如 "泰坦尼克号 (1997) UHD" 与 "Titanic.1997.UHD.iso"）
    m_work = _PAREN_WORK_YEAR_RE.match(str(dir_name or ""))
    if m_work:
        work_title = m_work.group("title").strip()
        work_year = m_work.group("year")
        if (
            len(re.sub(r"[\s._\-]+", "", work_title)) >= 2
            and not _is_generic_category_dir_name(work_title)
            and any("\u4e00" <= ch <= "\u9fff" for ch in work_title)
            and work_year in set(_YEAR_TOKEN_RE.findall(stem))
        ):
            return True
    return False


def _ensure_dir_chain_in_lsdir_cache(
    db: Session,
    *,
    account_id: int,
    drive_type: str,
    dest_parent: str,
    dir_fid_cache: dict[str, str],
) -> None:
    """M-23: 将新建/确保存在的目标父目录链补写入 DriveAccountLsdirCache，防止后续预览/冲突检测遗漏新建目录行。"""
    norm_dest = _norm_cloud_path(dest_parent)
    if norm_dest == "/":
        return
    segments = [seg for seg in norm_dest.strip("/").split("/") if seg]
    if not segments:
        return
    chain_paths: list[tuple[str, str, str]] = []
    cur = ""
    for seg in segments:
        parent_p = cur or "/"
        cur = f"{cur}/{seg}"
        chain_paths.append((cur, seg, parent_p))
    from app.services.drive_account_lsdir_cache import _ci_path_key, _is_ci_unique_dialect

    ci_unique = _is_ci_unique_dialect(db)
    existing_paths = {
        (_ci_path_key(_norm_cloud_path(str(fp))) if ci_unique else _norm_cloud_path(str(fp)))
        for (fp,) in db.execute(
            select(DriveAccountLsdirCache.full_path).where(
                DriveAccountLsdirCache.account_id == int(account_id),
                DriveAccountLsdirCache.full_path.in_([p for p, _, _ in chain_paths]),
            )
        ).all()
    }
    now_dt = datetime.now(timezone.utc)
    inserted = False
    for cur_path, seg_name, parent_p in chain_paths:
        lookup_k = _ci_path_key(cur_path) if ci_unique else cur_path
        if lookup_k in existing_paths:
            continue
        seg_fid = str(dir_fid_cache.get(cur_path) or "").strip()
        if not seg_fid:
            continue
        parent_fid = str(dir_fid_cache.get(parent_p) or ("0" if parent_p == "/" else "")).strip() or "0"
        db.add(
            DriveAccountLsdirCache(
                account_id=int(account_id),
                drive_type=str(drive_type or "").strip() or None,
                parent_fid=compact_lsdir_cache_fid(parent_fid, drive_type),
                fid=compact_lsdir_cache_fid(seg_fid, drive_type),
                full_path=cur_path,
                name=seg_name,
                is_dir=True,
                size=0,
                scanned_at=now_dt,
            )
        )
        inserted = True
    if inserted:
        db.flush()


def _load_adapter_for_move(account: DriveAccount) -> Any:
    if not AdapterFactory.supports_move(account.drive_type):
        raise bad_request(
            "BLURAY_MOVE_UNSUPPORTED",
            f"账号「{account.name}」（{account.drive_type}）暂未开放原生云端移动接口，仅支持扫描预览",
        )
    cfg = AdapterRegistry.parse_config_json(account.drive_type, account.config_json, account.cookie)
    adapter = AdapterFactory.create_adapter(
        account.drive_type,
        cookie=account.cookie or "", config=cfg,
        account_name=str(account.name or ""),
        generation=(account.id, account.credential_epoch),
    )
    if adapter is None:
        raise bad_request("DRIVE_ADAPTER_UNSUPPORTED", f"不支持的网盘类型：{account.drive_type}")
    try:
        if not getattr(adapter, "is_active", False):
            ok = adapter.init()
            if ok is False:
                raise RuntimeError(getattr(adapter, "last_init_error", None) or "账号认证初始化失败")
    except Exception as exc:
        raise bad_request("DRIVE_ACCOUNT_INIT_FAILED", f"网盘账号初始化失败：{humanize_adapter_error(exc)}")
    return adapter


def scan_bluray_discs(
    db: Session,
    *,
    account_id: int | None = None,
    source_root: str | None = None,
    target_dir: str = "/媒体库/蓝光原盘",
    include_bdmv: bool = True,
    include_iso: bool = True,
    include_remux_video: bool = True,
    min_iso_size_mb: int = 1024,
    min_video_size_gb: int = 20,
    video_keywords: str | None = DEFAULT_REMUX_VIDEO_KEYWORDS,
    move_matching_sidecars: bool = True,
    limit: int = 300,
) -> dict[str, Any]:
    """只读零网盘 API 扫描混在普通电影目录中的蓝光原盘（BDMV 目录 / .iso 镜像 / 封装版 4K 蓝光原盘电影 .mkv/.mp4）并预览目标路径与冲突。"""
    eff_target = _validate_target_dir(target_dir)
    eff_source_root = _norm_cloud_path(source_root) if str(source_root or "").strip() else "/"
    eff_min_iso_bytes = max(50, int(min_iso_size_mb or 1024)) * 1024 * 1024
    eff_min_video_gb = max(1, min(500, int(min_video_size_gb or 20)))
    eff_min_video_bytes = eff_min_video_gb * 1024 * 1024 * 1024
    raw_kw_str = DEFAULT_REMUX_VIDEO_KEYWORDS if video_keywords is None else str(video_keywords).strip()
    parsed_keywords = _parse_video_keywords(raw_kw_str)
    eff_limit = max(1, min(1000, int(limit or 300)))

    if not include_bdmv and not include_iso and not include_remux_video:
        raise bad_request("VALIDATION_ERROR", "请至少勾选一种原盘类型（BDMV 文件夹、.iso 镜像 或 4K/蓝光封装电影 .mkv/.mp4）")

    stmt_acc = select(DriveAccount).where(DriveAccount.enabled.is_(True)).order_by(DriveAccount.priority.asc(), DriveAccount.id.asc())
    if account_id is not None and int(account_id) > 0:
        stmt_acc = stmt_acc.where(DriveAccount.id == int(account_id))
    accounts = list(db.scalars(stmt_acc).all())
    if account_id is not None and int(account_id) > 0 and not accounts:
        raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "指定的网盘账号不存在或未启用")

    items_out: list[dict[str, Any]] = []
    skipped_already_in_target = 0
    skipped_unsafe_root = 0
    total_bdmv = 0
    total_iso = 0
    total_remux_video = 0
    total_bytes = 0

    for acc in accounts:
        acc_id = int(acc.id)
        acc_name = str(acc.name or f"account-{acc_id}")
        drive_type = str(acc.drive_type or "")
        supports_move = bool(AdapterFactory.supports_move(drive_type))

        # 收集目标蓝光目录下已有直系子项名称（零云盘 API 冲突预检）
        target_esc = _escape_like(eff_target)
        existing_in_target_lower: set[str] = set()
        t_rows = db.execute(
            select(DriveAccountLsdirCache.full_path, DriveAccountLsdirCache.name).where(
                DriveAccountLsdirCache.account_id == acc_id,
                DriveAccountLsdirCache.full_path.like(f"{target_esc}/%", escape="\\"),
                ~DriveAccountLsdirCache.full_path.like(f"{target_esc}/%/%", escape="\\"),
            )
        ).all()
        for t_fp, t_name in t_rows:
            nm = str(t_name or posixpath.basename(str(t_fp or ""))).strip().lower()
            if nm:
                existing_in_target_lower.add(nm)

        # 1) 定位所有 BDMV 目录
        bdmv_roots: dict[str, dict[str, Any]] = {}
        if include_bdmv:
            q_bdmv = select(
                DriveAccountLsdirCache.id,
                DriveAccountLsdirCache.fid,
                DriveAccountLsdirCache.full_path,
                DriveAccountLsdirCache.name,
            ).where(
                DriveAccountLsdirCache.account_id == acc_id,
                DriveAccountLsdirCache.is_dir.is_(True),
            )
            if eff_source_root != "/":
                q_bdmv = q_bdmv.where(DriveAccountLsdirCache.full_path.like(f"{_escape_like(eff_source_root)}/%", escape="\\"))
            for _rid, _fid, raw_fp, raw_nm in db.execute(q_bdmv).all():
                nm_low = str(raw_nm or posixpath.basename(str(raw_fp or ""))).strip().lower()
                if nm_low != "bdmv":
                    continue
                fp = _norm_cloud_path(str(raw_fp or ""))
                if _is_excluded_path(fp):
                    continue
                disc_root = _norm_cloud_path(posixpath.dirname(fp))
                # M-23: 多碟原盘（如 Movie/Disc1/BDMV + Movie/Disc2/BDMV）提升至片名父目录，保留片名并防重名撞车
                if _is_disc_subdir_name(posixpath.basename(disc_root)):
                    parent_work = _norm_cloud_path(posixpath.dirname(disc_root))
                    if (
                        parent_work != "/"
                        and not _is_excluded_path(parent_work)
                        and not _is_same_or_under(parent_work, eff_target)
                        and not _is_protected_or_category_dir(parent_work, scan_root=eff_source_root)
                    ):
                        disc_root = parent_work
                if _is_same_or_under(disc_root, eff_target):
                    skipped_already_in_target += 1
                    continue
                if _is_protected_or_category_dir(disc_root, scan_root=eff_source_root):
                    skipped_unsafe_root += 1
                    continue
                bdmv_roots.setdefault(
                    disc_root,
                    {
                        "disc_root": disc_root,
                        "bdmv_path": fp,
                        "size_bytes": 0,
                        "file_count": 0,
                        "has_certificate": False,
                        "has_m2ts": False,
                    },
                )

        # 2) 单遍游标扫描：汇总 BDMV 子树体积 + 发现 .iso 与封装版蓝光电影 + 统计各父目录视频/子项/伴随文件（用于判定是否独占作品目录）
        iso_candidates: list[dict[str, Any]] = []
        remux_candidates: list[dict[str, Any]] = []
        dir_video_count: dict[str, int] = defaultdict(int)
        dir_video_names: dict[str, list[str]] = defaultdict(list)
        dir_other_file_count: dict[str, int] = defaultdict(int)
        dir_sub_count: dict[str, int] = defaultdict(int)
        dir_sidecars: dict[str, list[str]] = defaultdict(list)
        dir_row_by_path: dict[str, tuple[int, str, str]] = {}

        like_src = f"{_escape_like(eff_source_root)}/%" if eff_source_root != "/" else None
        last_id = 0
        while True:
            q = (
                select(
                    DriveAccountLsdirCache.id,
                    DriveAccountLsdirCache.fid,
                    DriveAccountLsdirCache.full_path,
                    DriveAccountLsdirCache.name,
                    DriveAccountLsdirCache.is_dir,
                    DriveAccountLsdirCache.size,
                )
                .where(
                    DriveAccountLsdirCache.account_id == acc_id,
                    DriveAccountLsdirCache.id > last_id,
                )
                .order_by(DriveAccountLsdirCache.id.asc())
                .limit(_BATCH_CURSOR_SIZE)
            )
            if like_src is not None:
                q = q.where(DriveAccountLsdirCache.full_path.like(like_src, escape="\\"))
            batch = db.execute(q).all()
            if not batch:
                break
            last_id = int(batch[-1][0])
            for rid, fid, raw_fp, raw_nm, is_dir, size in batch:
                fp = _norm_cloud_path(str(raw_fp or ""))
                fname = str(raw_nm or posixpath.basename(fp)).strip()
                pdir = _norm_cloud_path(posixpath.dirname(fp) or "/")
                sz = int(size or 0)
                if is_dir:
                    dir_row_by_path[fp] = (int(rid), str(fid or ""), fname)
                    dir_sub_count[pdir] += 1
                    if fname.lower() == "certificate" and pdir in bdmv_roots:
                        bdmv_roots[pdir]["has_certificate"] = True
                    continue

                # 归属任意 BDMV 原盘根统计体积
                matched_bdmv = False
                if bdmv_roots:
                    cur_anc = pdir
                    while cur_anc and cur_anc != "/":
                        if cur_anc in bdmv_roots:
                            info = bdmv_roots[cur_anc]
                            info["size_bytes"] += sz
                            info["file_count"] += 1
                            if fname.lower().endswith(".m2ts"):
                                info["has_m2ts"] = True
                            matched_bdmv = True
                            break
                        nxt = _norm_cloud_path(posixpath.dirname(cur_anc))
                        if nxt == cur_anc:
                            break
                        cur_anc = nxt
                if matched_bdmv or _is_inside_bdmv_tree(fp):
                    continue

                ext = posixpath.splitext(fname)[1].lower()
                if ext in _VIDEO_EXTS:
                    dir_video_count[pdir] += 1
                    dir_video_names[pdir].append(fname)
                elif ext in _SIDECAR_EXTS:
                    dir_sidecars[pdir].append(fname)
                else:
                    dir_other_file_count[pdir] += 1

                if include_iso and ext == ".iso" and sz >= eff_min_iso_bytes and not _is_excluded_path(fp):
                    if _is_same_or_under(fp, eff_target):
                        skipped_already_in_target += 1
                        continue
                    iso_candidates.append(
                        {
                            "id": int(rid),
                            "fid": str(fid or ""),
                            "full_path": fp,
                            "parent_dir": pdir,
                            "name": fname,
                            "size_bytes": sz,
                        }
                    )
                elif include_remux_video and not _is_excluded_path(fp):
                    matched_remux, matched_kw = _match_remux_movie_video(
                        fp,
                        fname,
                        sz,
                        min_bytes=eff_min_video_bytes,
                        keywords=parsed_keywords,
                    )
                    if matched_remux:
                        if _is_same_or_under(fp, eff_target):
                            skipped_already_in_target += 1
                            continue
                        remux_candidates.append(
                            {
                                "id": int(rid),
                                "fid": str(fid or ""),
                                "full_path": fp,
                                "parent_dir": pdir,
                                "name": fname,
                                "size_bytes": sz,
                                "matched_keyword": matched_kw,
                            }
                        )

        # 若某些目录行本身在 source_root 之外（如 source_root 正好是其父），补查 BDMV/ISO/封装电影父目录 fid
        missing_dir_paths = [p for p in bdmv_roots if p not in dir_row_by_path]
        for iso in iso_candidates:
            if iso["parent_dir"] not in dir_row_by_path:
                missing_dir_paths.append(iso["parent_dir"])
        for rv in remux_candidates:
            if rv["parent_dir"] not in dir_row_by_path:
                missing_dir_paths.append(rv["parent_dir"])
        if missing_dir_paths:
            uniq_miss = list(dict.fromkeys(missing_dir_paths))
            for i in range(0, len(uniq_miss), 300):
                for rid, fid, raw_fp, raw_nm in db.execute(
                    select(
                        DriveAccountLsdirCache.id,
                        DriveAccountLsdirCache.fid,
                        DriveAccountLsdirCache.full_path,
                        DriveAccountLsdirCache.name,
                    ).where(
                        DriveAccountLsdirCache.account_id == acc_id,
                        DriveAccountLsdirCache.is_dir.is_(True),
                        DriveAccountLsdirCache.full_path.in_(uniq_miss[i : i + 300]),
                    )
                ).all():
                    fp_n = _norm_cloud_path(str(raw_fp or ""))
                    dir_row_by_path[fp_n] = (int(rid), str(fid or ""), str(raw_nm or posixpath.basename(fp_n)))

        # 3) 组装 BDMV 迁移项
        for disc_root, info in sorted(bdmv_roots.items()):
            dir_meta = dir_row_by_path.get(disc_root)
            dir_name = dir_meta[2] if dir_meta else posixpath.basename(disc_root)
            dir_fid = dir_meta[1] if dir_meta else ""
            dir_row_id = dir_meta[0] if dir_meta else 0
            dest_path = f"{eff_target}/{dir_name}"
            has_conflict = dir_name.lower() in existing_in_target_lower
            total_bdmv += 1
            total_bytes += int(info["size_bytes"])
            items_out.append(
                {
                    "item_key": f"{acc_id}:bdmv:{disc_root}",
                    "account_id": acc_id,
                    "account_name": acc_name,
                    "drive_type": drive_type,
                    "supports_move": supports_move,
                    "kind": "bdmv_dir",
                    "kind_label": "BDMV 蓝光文件夹原盘",
                    "move_unit": "dir",
                    "move_unit_label": "整目录原子移动（保 BDMV/NFO/海报）",
                    "row_id": dir_row_id,
                    "source_fid": dir_fid,
                    "source_path": disc_root,
                    "dest_parent_dir": eff_target,
                    "dest_path": dest_path,
                    "title": dir_name,
                    "size_bytes": int(info["size_bytes"]),
                    "file_count": int(info["file_count"]),
                    "has_certificate": bool(info["has_certificate"]),
                    "has_m2ts": bool(info["has_m2ts"]),
                    "conflict": has_conflict,
                    "conflict_note": "目标蓝光目录已存在同名文件夹（执行时默认跳过）" if has_conflict else "",
                }
            )

        # 4) 组装 ISO 迁移项（智能判断是否独占作品目录，防误搬大类目录）
        claimed_iso_dirs: set[str] = set()
        for iso in sorted(iso_candidates, key=lambda x: (-int(x["size_bytes"]), str(x["full_path"]))):
            pdir = iso["parent_dir"]
            if pdir in bdmv_roots:
                continue
            # 独占独立作品目录条件：非保护/分类大目录、该目录仅含这 1 个视频、无子目录、无杂文件，且目录名与 ISO 片名语义匹配
            pdir_meta = dir_row_by_path.get(pdir)
            is_solo_work_dir = (
                pdir_meta is not None
                and not _is_protected_or_category_dir(pdir, scan_root=eff_source_root)
                and dir_video_count.get(pdir, 0) == 1
                and dir_sub_count.get(pdir, 0) == 0
                and dir_other_file_count.get(pdir, 0) == 0
                and _dir_name_matches_iso_stem(pdir_meta[2], iso["name"])
                and pdir not in claimed_iso_dirs
            )
            total_iso += 1
            total_bytes += int(iso["size_bytes"])
            if is_solo_work_dir:
                claimed_iso_dirs.add(pdir)
                dir_row_id, dir_fid, dir_name = dir_row_by_path[pdir]
                dest_path = f"{eff_target}/{dir_name}"
                has_conflict = dir_name.lower() in existing_in_target_lower
                items_out.append(
                    {
                        "item_key": f"{acc_id}:iso_dir:{pdir}",
                        "account_id": acc_id,
                        "account_name": acc_name,
                        "drive_type": drive_type,
                        "supports_move": supports_move,
                        "kind": "iso_dir",
                        "kind_label": "蓝光 ISO 独立作品目录",
                        "move_unit": "dir",
                        "move_unit_label": "整目录原子移动（含同目录 NFO/海报/字幕）",
                        "row_id": dir_row_id,
                        "source_fid": dir_fid,
                        "source_path": pdir,
                        "dest_parent_dir": eff_target,
                        "dest_path": dest_path,
                        "title": dir_name,
                        "size_bytes": int(iso["size_bytes"]),
                        "file_count": 1,
                        "has_certificate": False,
                        "has_m2ts": False,
                        "conflict": has_conflict,
                        "conflict_note": "目标蓝光目录已存在同名文件夹（执行时默认跳过）" if has_conflict else "",
                    }
                )
            else:
                # 混放在大类/多片目录中：绝不搬父目录，为该 ISO 在目标蓝光目录下新建独立作品目录后仅移动该 ISO 文件
                stem = posixpath.splitext(iso["name"])[0].strip() or iso["name"]
                dest_parent = f"{eff_target}/{stem}"
                dest_path = f"{dest_parent}/{iso['name']}"
                has_conflict = stem.lower() in existing_in_target_lower
                items_out.append(
                    {
                        "item_key": f"{acc_id}:iso_file:{iso['full_path']}",
                        "account_id": acc_id,
                        "account_name": acc_name,
                        "drive_type": drive_type,
                        "supports_move": supports_move,
                        "kind": "iso_file",
                        "kind_label": "散落蓝光 ISO 镜像",
                        "move_unit": "file",
                        "move_unit_label": "自动建作品目录并单文件移入（不触碰原混合目录其他影片）",
                        "row_id": int(iso["id"]),
                        "source_fid": str(iso["fid"]),
                        "source_path": iso["full_path"],
                        "dest_parent_dir": dest_parent,
                        "dest_path": dest_path,
                        "title": stem,
                        "size_bytes": int(iso["size_bytes"]),
                        "file_count": 1,
                        "matching_sidecar_count": 0,
                        "matched_keyword": ".iso",
                        "has_certificate": False,
                        "has_m2ts": False,
                        "conflict": has_conflict,
                        "conflict_note": "目标蓝光目录已存在同名作品目录（执行时检查重名跳过）" if has_conflict else "",
                    }
                )

        # 5) 组装封装版 4K/蓝光原盘电影（.mkv/.mp4/.ts/.m2ts）迁移项（只针对电影；多版本目录自动分离保留原作品名）
        claimed_remux_dirs: set[str] = set()
        for rv in sorted(remux_candidates, key=lambda x: (-int(x["size_bytes"]), str(x["full_path"]))):
            pdir = rv["parent_dir"]
            if pdir in bdmv_roots or pdir in claimed_iso_dirs:
                continue
            pdir_meta = dir_row_by_path.get(pdir)
            pdir_name = pdir_meta[2] if pdir_meta else posixpath.basename(pdir)
            is_solo_work_dir = (
                pdir_meta is not None
                and not _is_protected_or_category_dir(pdir, scan_root=eff_source_root)
                and dir_video_count.get(pdir, 0) == 1
                and dir_sub_count.get(pdir, 0) == 0
                and dir_other_file_count.get(pdir, 0) == 0
                and _dir_name_matches_iso_stem(pdir_name, rv["name"])
                and pdir not in claimed_remux_dirs
            )
            total_remux_video += 1
            total_bytes += int(rv["size_bytes"])
            if is_solo_work_dir:
                claimed_remux_dirs.add(pdir)
                dir_row_id, dir_fid, dir_name = dir_row_by_path[pdir]
                dest_path = f"{eff_target}/{dir_name}"
                has_conflict = dir_name.lower() in existing_in_target_lower
                items_out.append(
                    {
                        "item_key": f"{acc_id}:remux_dir:{pdir}",
                        "account_id": acc_id,
                        "account_name": acc_name,
                        "drive_type": drive_type,
                        "supports_move": supports_move,
                        "kind": "remux_dir",
                        "kind_label": f"4K/蓝光封装电影目录（{rv['matched_keyword']}）",
                        "move_unit": "dir",
                        "move_unit_label": "整目录原子移动（独占作品目录，含同目录 NFO/海报/字幕）",
                        "row_id": dir_row_id,
                        "source_fid": dir_fid,
                        "source_path": pdir,
                        "dest_parent_dir": eff_target,
                        "dest_path": dest_path,
                        "title": dir_name,
                        "size_bytes": int(rv["size_bytes"]),
                        "file_count": 1 + len(dir_sidecars.get(pdir) or ()),
                        "matching_sidecar_count": 0,
                        "matched_keyword": str(rv["matched_keyword"]),
                        "has_certificate": False,
                        "has_m2ts": False,
                        "conflict": has_conflict,
                        "conflict_note": "目标蓝光目录已存在同名文件夹（执行时默认跳过）" if has_conflict else "",
                    }
                )
            else:
                # 多版本混放目录（如 终结者 (2026)/ 下含 1080P + 4K + 原盘.mkv）：保留原作品目录名，仅分离移走该原盘视频（及可选同名外挂字幕）
                dest_parent = _resolve_split_dest_parent(
                    eff_target,
                    parent_dir=pdir,
                    parent_name=pdir_name,
                    file_name=rv["name"],
                    scan_root=eff_source_root,
                )
                dest_folder_name = posixpath.basename(dest_parent)
                dest_path = f"{dest_parent}/{rv['name']}"
                sib_videos = dir_video_names.get(pdir) or ()
                matching_sc = [
                    sc_nm
                    for sc_nm in (dir_sidecars.get(pdir) or ())
                    if _is_matching_sidecar_for_video(rv["name"], sc_nm, sibling_video_names=sib_videos)
                ]
                sc_note = (
                    f"，并顺带移走 {len(matching_sc)} 个专属同前缀字幕/.nfo"
                    if (move_matching_sidecars and matching_sc)
                    else ""
                )
                has_conflict = dest_folder_name.lower() in existing_in_target_lower
                items_out.append(
                    {
                        "item_key": f"{acc_id}:remux_file:{rv['full_path']}",
                        "account_id": acc_id,
                        "account_name": acc_name,
                        "drive_type": drive_type,
                        "supports_move": supports_move,
                        "kind": "remux_file",
                        "kind_label": f"4K/蓝光封装电影分离（{rv['matched_keyword']}）",
                        "move_unit": "file",
                        "move_unit_label": f"保留作品目录仅分离该版本（不动同目录 1080P/普通 4K{sc_note}）",
                        "row_id": int(rv["id"]),
                        "source_fid": str(rv["fid"]),
                        "source_path": rv["full_path"],
                        "dest_parent_dir": dest_parent,
                        "dest_path": dest_path,
                        "title": dest_folder_name,
                        "size_bytes": int(rv["size_bytes"]),
                        "file_count": 1 + (len(matching_sc) if move_matching_sidecars else 0),
                        "matching_sidecar_count": len(matching_sc),
                        "matched_keyword": str(rv["matched_keyword"]),
                        "has_certificate": False,
                        "has_m2ts": False,
                        "conflict": has_conflict,
                        "conflict_note": "目标蓝光目录已存在同名作品目录（执行时仅跳过同名文件，可合并入同片目录）" if has_conflict else "",
                    }
                )

    items_out.sort(key=lambda x: (-int(x["size_bytes"]), str(x["source_path"])))
    total_found = len(items_out)
    truncated = total_found > eff_limit
    returned_items = items_out[:eff_limit]
    movable_count = sum(1 for it in items_out if it["supports_move"] and not it["conflict"])
    unsupported_count = sum(1 for it in items_out if not it["supports_move"])

    return {
        "ok": True,
        "source_root": eff_source_root,
        "target_dir": eff_target,
        "include_bdmv": bool(include_bdmv),
        "include_iso": bool(include_iso),
        "include_remux_video": bool(include_remux_video),
        "min_iso_size_mb": max(50, int(min_iso_size_mb or 1024)),
        "min_video_size_gb": eff_min_video_gb,
        "video_keywords": raw_kw_str,
        "move_matching_sidecars": bool(move_matching_sidecars),
        "total_found": total_found,
        "returned_count": len(returned_items),
        "truncated": truncated,
        "bdmv_count": total_bdmv,
        "iso_count": total_iso,
        "remux_video_count": total_remux_video,
        "movable_count": movable_count,
        "unsupported_count": unsupported_count,
        "skipped_already_in_target": skipped_already_in_target,
        "skipped_unsafe_root": skipped_unsafe_root,
        "total_bytes": total_bytes,
        "items": returned_items,
        "message": (
            f"发现 {total_found} 部混放蓝光原盘（BDMV {total_bdmv} / ISO {total_iso} / 封装电影 {total_remux_video}，"
            f"总计 {round(total_bytes / (1024 ** 3), 2)} GB；已位于目标目录跳过 {skipped_already_in_target}）"
        ),
    }


def _update_job(job_id: str, **fields: Any) -> dict[str, Any]:
    with _JOBS_LOCK:
        cur = _JOBS.get(job_id) or {"job_id": job_id}
        cur.update(fields)
        cur["updated_at"] = _now_utc_z()
        _JOBS[job_id] = cur
        return dict(cur)


def _prune_old_jobs() -> None:
    with _JOBS_LOCK:
        if len(_JOBS) <= _MAX_RETAINED_JOBS:
            return
        finished_ids = [jid for jid, st in _JOBS.items() if st.get("finished")]
        for jid in finished_ids[: max(0, len(_JOBS) - _MAX_RETAINED_JOBS)]:
            _JOBS.pop(jid, None)
            _CANCEL_EVENTS.pop(jid, None)


def get_bluray_job(job_id: str) -> dict[str, Any] | None:
    with _JOBS_LOCK:
        if job_id == "latest":
            if not _JOBS:
                return None
            latest = max(_JOBS.values(), key=lambda x: str(x.get("created_at") or ""))
            return dict(latest)
        item = _JOBS.get(job_id)
        return dict(item) if item else None


def pause_bluray_job(job_id: str) -> dict[str, Any]:
    with _JOBS_LOCK:
        ev = _CANCEL_EVENTS.get(job_id)
        job = _JOBS.get(job_id)
        if not job:
            raise not_found("BLURAY_MIGRATE_JOB_NOT_FOUND", f"蓝光原盘迁移任务 {job_id} 不存在或已过期")
        if ev is not None:
            ev.set()
        job["pause_requested"] = True
        snap = dict(job)
    background_job_manager.cancel("bluray_migrate", job_id, message="用户请求暂停蓝光原盘归集")
    return snap


def _assert_no_traversal(raw_path: str, *, code: str, label: str) -> None:
    text = str(raw_path or "").strip().replace("\\", "/")
    if "\x00" in text or any(seg == ".." for seg in text.split("/") if seg):
        raise bad_request(code, f"{label}包含非法字符或路径穿越段")


def _verify_bluray_source_in_cache(
    db: Session,
    *,
    account_id: int,
    src_path: str,
    is_dir: bool,
) -> tuple[bool, str]:
    """B-07 / B-01 / B-02: 服务端强制核验待迁移源路径真实存在于目录缓存且确属合法蓝光原盘（拦截 BDMV 内部 .m2ts、小体积与 WEB-DL/WEBRip 伪造请求）。"""
    src_path = _norm_cloud_path(src_path)
    if _is_inside_bdmv_tree(src_path):
        return False, f"安全拦截：禁止拆分 BDMV/CERTIFICATE 原盘内部目录或流文件（{src_path}），请整目录迁移原盘根"

    exact_row = db.execute(
        select(
            DriveAccountLsdirCache.id,
            DriveAccountLsdirCache.is_dir,
            DriveAccountLsdirCache.name,
            DriveAccountLsdirCache.size,
        ).where(
            DriveAccountLsdirCache.account_id == account_id,
            DriveAccountLsdirCache.full_path == src_path,
        ).limit(1)
    ).first()

    if not is_dir:
        if exact_row is None or bool(exact_row[1]):
            return False, f"安全拦截：缓存中未找到可迁移的蓝光原盘/电影文件 {src_path}"
        fname = str(exact_row[2] or posixpath.basename(src_path)).strip()
        fsize = int(exact_row[3] or 0)
        fname_low = fname.lower()
        ext = posixpath.splitext(fname_low)[1]
        if ext == ".iso":
            if fsize < _MIN_EXEC_ISO_BYTES:
                return False, f"安全拦截：ISO 文件体积过小（<{_MIN_EXEC_ISO_BYTES // (1024 * 1024)} MB），拒绝蓝光归集（{src_path}）"
            return True, ""
        if ext in _REMUX_VIDEO_EXTS:
            if _is_tv_episode_path_or_name(src_path, fname):
                return False, f"安全拦截：蓝光封装分离仅支持电影，已拦截剧集文件 {src_path}"
            if fsize < _MIN_EXEC_REMUX_VIDEO_BYTES:
                return False, f"安全拦截：电影文件体积低于最小安全底线（<{_MIN_EXEC_REMUX_VIDEO_BYTES // (1024 ** 3)} GB），拒绝迁移（{src_path}）"
            if _WEB_RIP_NOISE_RE.search(fname_low) and not _STRONG_DISC_RE.search(fname_low):
                return False, f"安全拦截：检测到 WEB-DL/WEBRip/HDTV 等非原盘流媒体影片，拒绝蓝光归集（{src_path}）"
            return True, ""
        return False, f"安全拦截：非 .iso 或 .mkv/.mp4/.ts/.m2ts 蓝光封装文件禁止走蓝光原盘迁移（{src_path}）"

    if exact_row is not None and not bool(exact_row[1]):
        return False, f"安全拦截：源路径 {src_path} 为普通文件而非蓝光目录"

    # P0-R4 (B-07): 目录迁移改为 SQL 精准查 BDMV 子目录/深层 BDMV 路径或直属 .iso 存在性（limit 1），
    # 避免含 >500 个花絮/字幕文件的合法蓝光目录因 .limit(500) 截断被误拒。
    esc_pref = _escape_like(src_path)
    esc_pref_lower = _escape_like(src_path.lower())
    bdmv_hit = db.execute(
        select(DriveAccountLsdirCache.id)
        .where(
            DriveAccountLsdirCache.account_id == account_id,
            or_(
                and_(
                    DriveAccountLsdirCache.is_dir.is_(True),
                    or_(
                        DriveAccountLsdirCache.full_path == f"{src_path}/BDMV",
                        func.lower(DriveAccountLsdirCache.full_path) == f"{src_path.lower()}/bdmv",
                    ),
                ),
                DriveAccountLsdirCache.full_path.like(f"{esc_pref}/BDMV/%", escape="\\"),
                func.lower(DriveAccountLsdirCache.full_path).like(f"{esc_pref_lower}/bdmv/%", escape="\\"),
            ),
        )
        .limit(1)
    ).first()
    if bdmv_hit is not None:
        return True, ""

    # M-23 / P1-R10: 支持多碟蓝光作品根目录（如 /电影/指环王/Disc1/BDMV），按 is_dir=True 且 lower(name)=="bdmv" 精准匹配无 .limit(16) 截断
    nested_bdmv_rows = db.execute(
        select(DriveAccountLsdirCache.full_path).where(
            DriveAccountLsdirCache.account_id == account_id,
            DriveAccountLsdirCache.is_dir.is_(True),
            func.lower(DriveAccountLsdirCache.name) == "bdmv",
            DriveAccountLsdirCache.full_path.like(f"{esc_pref}/%", escape="\\"),
        )
    ).all()
    src_prefix_slash = f"{src_path.lower()}/"
    for (cand_fp,) in nested_bdmv_rows:
        norm_cand = _norm_cloud_path(str(cand_fp or ""))
        if not norm_cand.lower().startswith(src_prefix_slash):
            continue
        rel_parts = [p for p in norm_cand[len(src_path) :].strip("/").split("/") if p]
        if len(rel_parts) >= 2 and _is_disc_subdir_name(rel_parts[0]) and rel_parts[1].lower() == "bdmv":
            return True, ""

    # P1-R10 (M-23) / B-02: 单 ISO / 单封装电影整目录执行端严格守卫（含体积底线与 WEB-DL 过滤）
    direct_children = db.execute(
        select(
            DriveAccountLsdirCache.name,
            DriveAccountLsdirCache.full_path,
            DriveAccountLsdirCache.is_dir,
            DriveAccountLsdirCache.size,
        ).where(
            DriveAccountLsdirCache.account_id == account_id,
            DriveAccountLsdirCache.full_path.like(f"{esc_pref}/%", escape="\\"),
            ~DriveAccountLsdirCache.full_path.like(f"{esc_pref}/%/%", escape="\\"),
        )
    ).all()
    iso_items: list[tuple[str, int]] = []
    remux_video_items: list[tuple[str, int]] = []
    has_other_dir = False
    has_other_non_sidecar = False
    for ch_name, ch_fp, ch_is_dir, ch_size in direct_children:
        if bool(ch_is_dir):
            has_other_dir = True
            continue
        nm = str(ch_name or posixpath.basename(str(ch_fp or ""))).strip()
        sz = int(ch_size or 0)
        ext = posixpath.splitext(nm.lower())[1]
        if ext == ".iso":
            iso_items.append((nm, sz))
        elif ext in _REMUX_VIDEO_EXTS:
            remux_video_items.append((nm, sz))
        elif ext in _VIDEO_EXTS or ext not in _SIDECAR_EXTS:
            has_other_non_sidecar = True
    if len(iso_items) == 1 and not remux_video_items:
        iso_name, iso_size = iso_items[0]
        if has_other_dir or has_other_non_sidecar:
            return False, f"安全拦截：目录 {src_path} 内混有其他视频/子目录或杂文件，禁止整目录迁移（请使用单 ISO 文件模式）"
        if iso_size < _MIN_EXEC_ISO_BYTES:
            return False, f"安全拦截：目录 {src_path} 内 ISO 体积低于 {_MIN_EXEC_ISO_BYTES // (1024 * 1024)} MB，拒绝整目录迁移"
        if not _dir_name_matches_iso_stem(posixpath.basename(src_path), iso_name):
            return False, f"安全拦截：目录 {src_path} 与 ISO 文件名 {iso_name} 不匹配，拒绝整目录迁移"
        return True, ""
    if len(iso_items) > 1:
        return False, f"安全拦截：目录 {src_path} 包含多个 ISO 镜像，禁止整目录迁移"
    if len(remux_video_items) == 1 and not iso_items:
        rv_name, rv_size = remux_video_items[0]
        if has_other_dir or has_other_non_sidecar:
            return False, f"安全拦截：目录 {src_path} 内混有其他视频/子目录或杂文件，禁止整目录迁移（请使用多版本单文件分离模式）"
        if _is_tv_episode_path_or_name(f"{src_path}/{rv_name}", rv_name):
            return False, f"安全拦截：蓝光封装归集仅支持电影，已拦截剧集目录 {src_path}"
        if rv_size < _MIN_EXEC_REMUX_VIDEO_BYTES:
            return False, f"安全拦截：目录 {src_path} 内影片体积低于 {_MIN_EXEC_REMUX_VIDEO_BYTES // (1024 ** 3)} GB，拒绝整目录迁移"
        rv_low = rv_name.lower()
        if _WEB_RIP_NOISE_RE.search(rv_low) and not _STRONG_DISC_RE.search(rv_low):
            return False, f"安全拦截：目录 {src_path} 内影片为 WEB-DL/WEBRip 等非原盘流媒体版本，拒绝整目录迁移"
        if not _dir_name_matches_iso_stem(posixpath.basename(src_path), rv_name):
            return False, f"安全拦截：目录 {src_path} 与影片名 {rv_name} 不匹配，拒绝整目录迁移"
        return True, ""
    if len(remux_video_items) > 1 or (iso_items and remux_video_items):
        return False, f"安全拦截：目录 {src_path} 内混有其他视频（含多个视频版本），禁止整目录迁移（请使用单文件分离模式）"

    any_desc = db.execute(
        select(DriveAccountLsdirCache.id)
        .where(
            DriveAccountLsdirCache.account_id == account_id,
            DriveAccountLsdirCache.full_path.like(f"{esc_pref}/%", escape="\\"),
        )
        .limit(1)
    ).first()
    if any_desc is None:
        return False, f"安全拦截：目录缓存中不存在源路径 {src_path} 的蓝光内容，请先刷新网盘缓存"
    return False, f"安全拦截：目录 {src_path} 下未检出 BDMV 子目录或 .iso 蓝光镜像，拒绝整目录迁移"


def _validate_bluray_plan(
    db: Session,
    *,
    target_dir: str,
    items: list[dict[str, Any]],
) -> tuple[str, dict[int, list[dict[str, Any]]]]:
    eff_target = _validate_target_dir(target_dir)
    if not items:
        raise bad_request("VALIDATION_ERROR", "请至少勾选 1 部待迁移的蓝光原盘")

    per_account: dict[int, list[dict[str, Any]]] = defaultdict(list)
    seen_paths: set[tuple[int, str]] = set()

    for raw in items:
        acc_id = int(raw.get("account_id") or 0)
        raw_src = str(raw.get("source_path") or "").strip()
        if raw_src:
            _assert_no_traversal(raw_src, code="BLURAY_SOURCE_PROTECTED", label="待迁移源路径")
        raw_dp_pre = str(raw.get("dest_parent_dir") or "").strip()
        if raw_dp_pre:
            _assert_no_traversal(raw_dp_pre, code="BLURAY_TARGET_INVALID", label="目标父目录")
        src_path = _norm_cloud_path(raw_src)
        move_unit = str(raw.get("move_unit") or "dir").strip().lower()
        is_dir = move_unit == "dir"
        if acc_id <= 0 or src_path == "/" or (acc_id, src_path) in seen_paths:
            continue
        if _is_excluded_path(src_path):
            raise bad_request("BLURAY_SOURCE_PROTECTED", f"安全拦截：禁止迁移受保护路径 {src_path}")
        if is_dir and _is_protected_or_category_dir(src_path, scan_root="/"):
            raise bad_request("BLURAY_SOURCE_PROTECTED", f"安全拦截：禁止迁移顶层或分类目录 {src_path}")
        if _is_same_or_under(src_path, eff_target):
            continue
        if is_dir and _is_same_or_under(eff_target, src_path):
            raise bad_request("BLURAY_TARGET_INVALID", f"目标目录 {eff_target} 不能位于待迁移源目录 {src_path} 内部")

        acc = db.get(DriveAccount, acc_id)
        if acc is None or not bool(acc.enabled):
            raise not_found("DRIVE_ACCOUNT_NOT_FOUND", f"账号 id={acc_id} 不存在或未启用")
        if not AdapterFactory.supports_move(acc.drive_type):
            raise bad_request(
                "BLURAY_MOVE_UNSUPPORTED",
                f"账号「{acc.name}」（{acc.drive_type}）暂不支持云端移动，请取消勾选该账号条目",
            )

        ok_src, src_err = _verify_bluray_source_in_cache(
            db,
            account_id=acc_id,
            src_path=src_path,
            is_dir=is_dir,
        )
        if not ok_src:
            raise bad_request("BLURAY_SOURCE_PROTECTED", src_err)

        # 计算最终目标父目录与完整目标路径
        name = posixpath.basename(src_path)
        if is_dir:
            dest_parent = eff_target
            dest_path = f"{eff_target}/{name}"
        else:
            stem = posixpath.splitext(name)[0].strip() or name
            if raw_dp_pre:
                norm_dp = _norm_cloud_path(raw_dp_pre)
                if not _is_same_or_under(norm_dp, eff_target):
                    raise bad_request("BLURAY_TARGET_INVALID", f"目标父目录 {norm_dp} 必须位于蓝光目标目录 {eff_target} 之内")
                dest_parent = norm_dp
            else:
                dest_parent = f"{eff_target}/{stem}"
            dest_path = f"{dest_parent}/{name}"

        seen_paths.add((acc_id, src_path))
        per_account[acc_id].append(
            {
                "account_id": acc_id,
                "source_path": src_path,
                "source_fid": "",
                "is_dir": is_dir,
                "name": name,
                "dest_parent_dir": dest_parent,
                "dest_path": dest_path,
                "size_bytes": int(raw.get("size_bytes") or 0),
            }
        )

    if not per_account:
        raise bad_request("VALIDATION_ERROR", "无可执行的蓝光原盘迁移项（可能均已位于目标目录中）")
    return eff_target, per_account


def _move_matching_sidecars_after_video(
    adapter: Any,
    *,
    account_id: int,
    src_video_path: str,
    dest_parent: str,
    dest_parent_fid: str,
    dest_names_lower: set[str],
) -> list[tuple[str, str, str]]:
    """M-01: 多版本单文件分离后，按服务端缓存核验顺带移走专属外挂字幕/.nfo（排除兄弟视频字幕与共享海报），并逐个核验真实落盘后才允许迁移缓存。"""
    src_parent = _norm_cloud_path(posixpath.dirname(src_video_path) or "/")
    video_name = posixpath.basename(src_video_path)
    esc_parent = _escape_like(src_parent)
    candidates: list[tuple[str, str]] = []
    with SessionLocal() as rdb:
        rows = rdb.execute(
            select(DriveAccountLsdirCache.full_path, DriveAccountLsdirCache.name).where(
                DriveAccountLsdirCache.account_id == int(account_id),
                DriveAccountLsdirCache.is_dir.is_(False),
                DriveAccountLsdirCache.full_path.like(f"{esc_parent}/%", escape="\\"),
                ~DriveAccountLsdirCache.full_path.like(f"{esc_parent}/%/%", escape="\\"),
            )
        ).all()
        sibling_video_names: list[str] = []
        file_entries: list[tuple[str, str]] = []
        for raw_fp, raw_nm in rows:
            fp = _norm_cloud_path(str(raw_fp or ""))
            nm = str(raw_nm or posixpath.basename(fp)).strip()
            file_entries.append((fp, nm))
            if posixpath.splitext(nm.lower())[1] in _VIDEO_EXTS and nm.lower() != video_name.lower():
                sibling_video_names.append(nm)
        for fp, nm in file_entries:
            if (
                _is_matching_sidecar_for_video(video_name, nm, sibling_video_names=sibling_video_names)
                and nm.lower() not in dest_names_lower
            ):
                candidates.append((fp, nm))

    if not candidates:
        return []

    resolved: list[tuple[str, str, str]] = []
    for sc_path, sc_name in candidates:
        sc_fid = applier.resolve_fid_with_fallback(adapter, sc_path)
        if sc_fid:
            resolved.append((sc_path, sc_name, sc_fid))
    if not resolved:
        return []

    resp = applier._call_with_retry(
        adapter.move_files,
        [fid for _, _, fid in resolved],
        dest_parent_fid,
        retries=1,
    )
    code = resp.get("code") if isinstance(resp, dict) else None
    if code not in (None, 0, "0"):
        logger.warning(
            "bluray_migrate matching sidecar move skipped video=%s count=%s code=%s msg=%s",
            src_video_path,
            len(resolved),
            code,
            (resp or {}).get("message") if isinstance(resp, dict) else "",
        )
        return []

    moved_pairs: list[tuple[str, str, str]] = []
    for sc_path, sc_name, sc_fid in resolved:
        sc_ok, sc_err = applier.verify_move_landed(
            adapter,
            dest_parent_fid,
            moved_fid=applier.derive_moved_fid(sc_fid, f"{dest_parent}/{sc_name}", {}),
            expected_name=sc_name,
            expect_dir=False,
        )
        if not sc_ok:
            logger.warning(
                "bluray_migrate matching sidecar landing check failed video=%s sidecar=%s err=%s",
                src_video_path,
                sc_name,
                sc_err,
            )
            continue
        dest_names_lower.add(sc_name.lower())
        moved_pairs.append((sc_path, f"{dest_parent}/{sc_name}", sc_fid))
    return moved_pairs


def _execute_bluray_job(
    job_id: str,
    *,
    target_dir: str,
    per_account: dict[int, list[dict[str, Any]]],
    conflict_policy: str,
    sync_strm: bool,
    cancel_ev: threading.Event,
    ctx: JobContext,
    move_matching_sidecars: bool = True,
) -> dict[str, Any]:
    total_planned = sum(len(v) for v in per_account.values())
    moved_count = 0
    sidecars_moved = 0
    skipped_count = 0
    failed_count = 0
    moved_bytes = 0
    strm_updated = 0
    media_refreshed = False
    needs_full_rebuild = False
    errors: list[str] = []
    processed = 0
    paused = False
    testing_fast = os.getenv("XXM_TESTING") == "1"

    _update_job(job_id, status="running", stage="moving", message=f"开始迁移 {total_planned} 部蓝光原盘至 {target_dir}...")

    for acc_id, items in per_account.items():
        if cancel_ev.is_set() or ctx.cancelled:
            paused = True
            break
        # m-13: 短会话读取账号元数据后立即关闭，绝不跨云端 HTTP 与 pace sleep 占用 DB 连接
        with SessionLocal() as db:
            acc = db.get(DriveAccount, int(acc_id))
            if acc is None or not bool(acc.enabled):
                failed_count += len(items)
                processed += len(items)
                errors.append(f"账号 id={acc_id} 不存在或已停用")
                continue
            acc_name = str(acc.name or f"account-{acc_id}")
            drive_type = str(acc.drive_type or "").lower()
            path_fids = drive_type in ("openlist", "baidu")
            lock_key = normalize_account_key(acc_name)
            pace_sec = 0.0 if testing_fast else (1.0 if drive_type == "115" else 0.5)
            try:
                adapter = _load_adapter_for_move(acc)
            except Exception as exc:
                failed_count += len(items)
                processed += len(items)
                errors.append(f"{acc_name}: {str(exc)[:160]}")
                continue

        dir_fid_cache: dict[str, str] = {}
        dir_names_cache: dict[str, set[str]] = {}

        for idx, it in enumerate(items):
            if cancel_ev.is_set() or ctx.cancelled:
                paused = True
                break
            src_path = it["source_path"]
            dest_parent = it["dest_parent_dir"]
            dest_path = it["dest_path"]
            is_dir = bool(it["is_dir"])
            item_name = it["name"]

            try:
                with acquire_account_write(
                    lock_key,
                    paths=[src_path, dest_parent],
                    owner="bluray_migrate:execute",
                    wait_seconds=10.0,
                ):
                    # 1) B-07: 仅信任实时解析的云端源路径 fid，严禁回退使用客户端传入的不可信 source_fid
                    src_fid = applier.resolve_fid_with_fallback(adapter, src_path)
                    if not src_fid:
                        failed_count += 1
                        if len(errors) < 20:
                            errors.append(f"{src_path}: 未能在云端定位源路径 fid")
                        processed += 1
                        continue

                    # 2) 确保目标父目录存在
                    dest_parent_fid = applier.ensure_dir_path(adapter, dest_parent, dir_fid_cache, create=True)
                    if not dest_parent_fid:
                        failed_count += 1
                        if len(errors) < 20:
                            errors.append(f"{src_path}: 无法创建目标目录 {dest_parent}")
                        processed += 1
                        continue

                    # 3) 实时重名冲突检测（默认 skip 绝不覆盖）
                    if dest_parent_fid not in dir_names_cache:
                        dir_names_cache[dest_parent_fid] = {
                            n.lower() for n in applier.list_dir_names(adapter, dest_parent_fid, only_files=False)
                        }
                    if item_name.lower() in dir_names_cache[dest_parent_fid]:
                        skipped_count += 1
                        processed += 1
                        _update_job(
                            job_id,
                            done=processed,
                            total=total_planned,
                            percent=min(99, int(round((processed / max(1, total_planned)) * 100))),
                            skipped=skipped_count,
                            message=f"跳过目标已存在：{dest_path}",
                        )
                        continue

                    # 4) 执行云端原子移动 + 落盘核验
                    resp = applier._call_with_retry(adapter.move_files, [src_fid], dest_parent_fid, retries=2)
                    code = resp.get("code") if isinstance(resp, dict) else None
                    if code not in (None, 0, "0"):
                        msg = (resp or {}).get("message") if isinstance(resp, dict) else ""
                        raise RuntimeError(f"云盘移动失败：code={code} {msg}")

                    verified, verify_err = applier.verify_move_landed(
                        adapter,
                        dest_parent_fid,
                        moved_fid=applier.derive_moved_fid(src_fid, dest_path, resp),
                        expected_name=item_name,
                        expect_dir=is_dir,
                    )
                    if not verified:
                        raise RuntimeError(verify_err or "移动后目标目录未校验到落盘文件")

                    dir_names_cache[dest_parent_fid].add(item_name.lower())

                    # 4.5) 多版本单文件分离且用户勾选联动时，顺带移走同名前缀外挂字幕/专属伴随
                    moved_sidecars_for_item: list[tuple[str, str, str]] = []
                    if move_matching_sidecars and not is_dir:
                        try:
                            moved_sidecars_for_item = _move_matching_sidecars_after_video(
                                adapter,
                                account_id=acc_id,
                                src_video_path=src_path,
                                dest_parent=dest_parent,
                                dest_parent_fid=dest_parent_fid,
                                dest_names_lower=dir_names_cache[dest_parent_fid],
                            )
                        except Exception as sc_exc:
                            logger.warning(
                                "bluray_migrate matching sidecar move failed video=%s err=%s",
                                src_path,
                                sc_exc,
                            )

                    # 5) 短会话写入新建目标父目录缓存行、迁移 lsdir_cache 路径（含后代子树与伴随字幕）并 O(1) 同步 .strm
                    with SessionLocal() as write_db:
                        try:
                            _ensure_dir_chain_in_lsdir_cache(
                                write_db,
                                account_id=acc_id,
                                drive_type=drive_type,
                                dest_parent=dest_parent,
                                dir_fid_cache=dir_fid_cache,
                            )
                            relocate_lsdir_cache_entry(
                                write_db,
                                account_id=acc_id,
                                old_full_path=src_path,
                                new_full_path=dest_path,
                                new_parent_fid=dest_parent_fid,
                                is_dir=is_dir,
                            )
                            for sc_old, sc_new, _sc_fid in moved_sidecars_for_item:
                                relocate_lsdir_cache_entry(
                                    write_db,
                                    account_id=acc_id,
                                    old_full_path=sc_old,
                                    new_full_path=sc_new,
                                    new_parent_fid=dest_parent_fid,
                                    is_dir=False,
                                )
                            write_db.commit()

                            write_acc = write_db.get(DriveAccount, int(acc_id))
                            if sync_strm and write_acc is not None:
                                # M-01: 先推送已落盘伴随字幕/.nfo 的增量 move（在旧 .strm 删盘前抢先本地搬迁已有镜像，并标脏目标目录触发补齐）
                                strm_ops: list[IncrementalStrmOp] = [
                                    IncrementalStrmOp(
                                        op="move",
                                        old_path=sc_old,
                                        full_path=sc_new,
                                        is_dir=False,
                                        fid=sc_new if path_fids else sc_fid,
                                    )
                                    for sc_old, sc_new, sc_fid in moved_sidecars_for_item
                                ]
                                strm_ops.append(
                                    IncrementalStrmOp(
                                        op="move",
                                        old_path=src_path,
                                        full_path=dest_path,
                                        is_dir=is_dir,
                                        fid=dest_path if path_fids else src_fid,
                                        file_size=int(it.get("size_bytes") or 0),
                                    )
                                )
                                inc = apply_incremental_strm_ops(
                                    write_db,
                                    account=write_acc,
                                    ops=strm_ops,
                                    allow_delete=True,
                                    trigger="bluray_migrate.execute",
                                )
                                strm_updated += int(inc.get("added") or 0) + int(inc.get("updated") or 0) + int(inc.get("removed") or 0)
                                media_refreshed = media_refreshed or bool(inc.get("media_refresh_triggered"))
                                needs_full_rebuild = needs_full_rebuild or bool(inc.get("needs_full_rebuild"))
                                write_db.commit()

                            if write_acc is not None:
                                old_parent = _norm_cloud_path(posixpath.dirname(src_path) or "/")
                                notify_mutation(
                                    write_acc,
                                    [old_parent, dest_parent],
                                    write_through_done=True,
                                    invalidate_adapter_cache=True,
                                    source="bluray_migrate:execute",
                                )
                        except Exception:
                            write_db.rollback()
                            raise
                    moved_count += 1
                    sidecars_moved += len(moved_sidecars_for_item)
                    moved_bytes += int(it.get("size_bytes") or 0)
            except Exception as exc:
                failed_count += 1
                if len(errors) < 20:
                    errors.append(f"{src_path}: {humanize_adapter_error(exc)[:140]}")
            processed += 1
            _update_job(
                job_id,
                done=processed,
                total=total_planned,
                percent=min(99, int(round((processed / max(1, total_planned)) * 100))),
                moved=moved_count,
                skipped=skipped_count,
                failed=failed_count,
                moved_bytes=moved_bytes,
                strm_updated=strm_updated,
                media_refreshed=media_refreshed,
                errors=errors,
                message=f"正在迁移 {acc_name}（{processed}/{total_planned}，成功 {moved_count} / 跳过 {skipped_count}）",
            )
            if pace_sec > 0 and idx + 1 < len(items):
                time.sleep(pace_sec)

    rebuild_scheduled = False
    if sync_strm and needs_full_rebuild and moved_count > 0:
        try:
            from app.services.dl302_strm_parts.jobs import submit_strm_rebuild_job

            with SessionLocal() as rb_db:
                rebuild_scheduled = bool(submit_strm_rebuild_job(rb_db, trigger="bluray_migrate.needs_full_rebuild"))
        except Exception as rb_exc:
            logger.warning("bluray_migrate schedule 0-API STRM rebuild failed err=%s", rb_exc)

    final_status = "paused" if paused else ("completed" if failed_count == 0 else "partial")
    summary = (
        f"{'已安全暂停' if paused else '蓝光原盘归集完成'}：迁移 {moved_count}/{total_planned} 部至 {target_dir}"
        f"（{round(moved_bytes / (1024 ** 3), 2)} GB，跳过重名 {skipped_count}"
        + (f"，联动伴随 {sidecars_moved} 个" if sidecars_moved else "")
        + (f"，同步更新 STRM {strm_updated}" if strm_updated else "")
        + ("，已触发 0-API 存量 STRM 重写" if rebuild_scheduled else "")
        + ("，已局部刷新媒体库" if media_refreshed else "")
        + (f"，失败 {failed_count}" if failed_count else "")
        + "）"
    )
    final_state = _update_job(
        job_id,
        status=final_status,
        stage=final_status,
        finished=True,
        paused=paused,
        done=processed,
        total=total_planned,
        percent=100 if not paused else int(round((processed / max(1, total_planned)) * 100)),
        moved=moved_count,
        sidecars_moved=sidecars_moved,
        skipped=skipped_count,
        failed=failed_count,
        moved_bytes=moved_bytes,
        strm_updated=strm_updated,
        media_refreshed=media_refreshed,
        needs_full_rebuild=needs_full_rebuild,
        rebuild_scheduled=rebuild_scheduled,
        errors=errors,
        message=summary,
    )
    try:
        with SessionLocal() as log_db:
            operation_logs.write_operation_log(
                log_db,
                module="bluray_migrate",
                action="execute",
                status="stopped" if paused else ("partial" if failed_count else "success"),
                trigger="manual",
                target_type="cloud",
                target_id=job_id,
                target_name=target_dir,
                summary=summary,
                detail={
                    "job_id": job_id,
                    "target_dir": target_dir,
                    "moved": moved_count,
                    "skipped": skipped_count,
                    "failed": failed_count,
                    "moved_bytes": moved_bytes,
                    "strm_updated": strm_updated,
                    "media_refreshed": media_refreshed,
                    "errors": errors[:10],
                },
            )
            log_db.commit()
    except Exception as log_exc:
        logger.debug("write bluray_migrate operation log skipped: %s", log_exc)
    return final_state


def submit_bluray_migrate_job(
    db: Session,
    *,
    target_dir: str,
    items: list[dict[str, Any]],
    conflict_policy: str = "skip",
    sync_strm: bool = True,
    move_matching_sidecars: bool = True,
) -> dict[str, Any]:
    """提交后台异步蓝光原盘归集任务（通过 BackgroundJobManager 统一排队，零裸线程）。"""
    eff_target, per_account = _validate_bluray_plan(db, target_dir=target_dir, items=items)
    total_planned = sum(len(v) for v in per_account.values())

    with _JOBS_LOCK:
        for existing in _JOBS.values():
            if not existing.get("finished"):
                raise bad_request("BLURAY_MIGRATE_JOB_BUSY", "已有蓝光原盘归集任务正在运行，请等待完成或先暂停")
        job_id = f"bluray-{uuid.uuid4().hex[:10]}"
        cancel_ev = threading.Event()
        _CANCEL_EVENTS[job_id] = cancel_ev
        init_state = {
            "job_id": job_id,
            "target_dir": eff_target,
            "status": "queued",
            "stage": "queued",
            "finished": False,
            "paused": False,
            "pause_requested": False,
            "done": 0,
            "total": total_planned,
            "percent": 0,
            "moved": 0,
            "sidecars_moved": 0,
            "skipped": 0,
            "failed": 0,
            "moved_bytes": 0,
            "strm_updated": 0,
            "media_refreshed": False,
            "errors": [],
            "message": f"已排队迁移 {total_planned} 部蓝光原盘至 {eff_target}",
            "created_at": _now_utc_z(),
            "updated_at": _now_utc_z(),
        }
        _JOBS[job_id] = dict(init_state)

    _prune_old_jobs()

    def _runner(ctx: JobContext) -> dict[str, Any]:
        try:
            return _execute_bluray_job(
                job_id,
                target_dir=eff_target,
                per_account=per_account,
                conflict_policy=str(conflict_policy or "skip").strip().lower(),
                sync_strm=bool(sync_strm),
                move_matching_sidecars=bool(move_matching_sidecars),
                cancel_ev=cancel_ev,
                ctx=ctx,
            )
        except Exception as exc:
            logger.exception("bluray_migrate background job crashed job_id=%s", job_id)
            err_msg = humanize_adapter_error(exc)[:160]
            return _update_job(
                job_id,
                status="failed",
                stage="failed",
                finished=True,
                paused=False,
                message=f"蓝光原盘归集异常中断：{err_msg}",
                errors=[err_msg],
            )

    def _on_queued_cancel() -> None:
        _update_job(
            job_id,
            status="paused",
            stage="paused",
            finished=True,
            paused=True,
            message="蓝光原盘归集在排队阶段已取消",
        )

    try:
        background_job_manager.submit(
            "bluray_migrate",
            _runner,
            name=f"蓝光原盘归集（{total_planned} 部）",
            max_concurrency=1,
            job_id=job_id,
            cancel_event=cancel_ev,
            on_cancel=_on_queued_cancel,
            stoppable=True,
        )
    except Exception:
        with _JOBS_LOCK:
            _JOBS.pop(job_id, None)
            _CANCEL_EVENTS.pop(job_id, None)
        raise
    return {"ok": True, "job_id": job_id, "job": init_state, "message": init_state["message"]}
