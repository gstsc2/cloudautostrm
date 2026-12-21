"""三层 MetaInfoPath 自底向上融合引擎（透明目录穿透 + 双语目录融合 + 外层多季不覆写内层单季）。"""

from __future__ import annotations

from dataclasses import dataclass
import os
import re
from typing import Sequence

from app.services.media_parser._dirty_dict import DIRTY_CJK_NOISE_TOKENS
from app.services.media_parser._tech_tags import extract_arc_key
from app.services.media_parser._edition_and_disc import (
    KNOWN_NUMERIC_SHORT_TITLES,
    apply_disc_structure_override,
    detect_disc_structure_anchor,
)
from app.services.media_parser.anime_channel import is_anime, parse_anime_name
from app.services.media_parser.normalizers import (
    clean_anti_censorship_text,
    extract_homophone_dir_hint,
    is_multi_season_range_dir,
    normalize_title_key,
    parse_cn_number,
    rescue_obfuscated_bracket_title,
    strip_collection_dir_suffix,
    strip_leading_platform_prefix,
    unescape_media_name,
)
from app.services.media_parser.types import (
    PATH_TYPE_HINTS,
    ParsedMedia,
    STOP_ROOT_DIRS,
    is_stop_root_dir,
    is_transparent_wrapper_dir,
    strip_known_media_ext,
)
from app.services.media_parser.video_channel import parse_video_name, starts_with_extra_marker
from app.services.media_parser.words_bridge import extract_embedded_meta_tag, strip_embedded_meta_tags

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_RE_YEAR_PAREN_IN_DIR = re.compile(r"[\(（\[【]\s*((?:19|20)\d{2})\s*[\)）\]】]")
_RE_YEAR_IN_DIR = re.compile(r"[\(（\[【\s._\-]((?:19|20)\d{2})(?:[\)）\]】\s._\-]|$)")
_RE_DIR_DECORATION = re.compile(r"\{\[[^\]]*\]\}|\{[^}]*\}|[\(（]\s*(?:19|20)\d{2}\s*[\)）]|\[[^\]]*\]|【[^】]*】")
_RE_AUDIO_CH = re.compile(r"(?<![A-Za-z0-9])(?:[257]\s*[.\s]\s*[01](?:\s*[.\s]\s*[24])?)(?![A-Za-z0-9])")

# 纯结构目录（季/特别篇/花絮等，不是作品名）
_STRUCTURAL_DIR_RE = re.compile(
    r"^(?:season[\s._\-]*0*(\d{1,2})|series[\s._\-]*0*(\d{1,2})|s0*(\d{1,2})|"
    r"第\s*([0-9]{1,2}|[一二两三四五六七八九十百]{1,4})\s*季|"
    r"specials?|sp|extras?|bonus|ova|oad|花絮|字幕|subs?|scans?|预告|先导|trailer|teaser|制作特辑|彩蛋|访谈|发布会|behind)$",
    re.I,
)
_STRUCTURAL_SEASON_PREFIX_RE = re.compile(
    r"^\s*(?:season[\s._\-]*0*(\d{1,2})|series[\s._\-]*0*(\d{1,2})|s0*(\d{1,2})|"
    r"第\s*([0-9]{1,2}|[一二两三四五六七八九十百]{1,4})\s*季)"
    r"(?:[\s._\-:：/|]+.*)?$",
    re.I,
)
_RE_EMBEDDED_SINGLE_SEASON = re.compile(
    r"(?:^|[\s._\-/])(?:season[\s._\-]*0*(\d{1,2})|(?<![A-Za-z0-9])s0*(\d{1,2})(?![Ee\d\-~～至到])|"
    r"第\s*([0-9]{1,2}|[一二两三四五六七八九十百]{1,4})\s*季)(?=$|[\s._\-/])",
    re.I,
)
_RE_RELEASE_GROUP_DIR = re.compile(
    r"(?<=[.\s_])(?:x264|x265|h\.?264|h\.?265|hevc|avc|av1|bluray|blu-ray|bdrip|web-?dl|webrip|"
    r"hdtv|remux|2160p|1080p|720p|aac|ac3|ddp\d?(?:\.\d)?|dts(?:-hd)?|truehd|flac)-[A-Za-z0-9@._]+(?=$|[\s._])",
    re.I,
)
_RE_PACK_DIR_KW = re.compile(
    r"[\(（\[【]\s*(?:全\s*\d{1,4}\s*[集话話期]|\d{1,4}\s*[集话話期]\s*全|全集|完结)\s*[\)）\]】]"
    r"|COMPLETE|SEASON\s*\d+\s*COMPLETE|全集|全\s*\d+\s*集|\d{1,4}\s*[集话話期]\s*全|完结|整季|合集",
    re.I,
)
_DIR_TECH_NOISE = (
    frozenset(
        {
            "4k", "8k", "uhd", "hdr", "hdr10", "hdr10+", "dv", "dovi", "dolby", "vision", "atmos", "sdr", "hlg",
            "bluray", "blu-ray", "blu", "ray", "bd", "bdrip", "brrip", "webrip", "web", "web-dl", "webdl", "dl", "hdtv", "remux",
            "hevc", "avc", "x264", "x265", "h264", "h265", "av1", "10bit", "8bit", "60fps", "aac", "ac3", "eac3", "ddp", "ddpa", "dd", "dd+",
            "dts", "dts-hd", "hd", "ma", "truehd", "flac", "mp3", "opus", "chs", "cht", "big5", "sub", "subs", "complete", "hq", "imax", "edr",
            "中字", "中文字幕", "中英字幕", "简繁", "简繁日", "字幕", "内封", "内嵌", "国语", "粤语", "双语",
            "国粤双语", "高清", "超清", "蓝光", "无水印", "高码率", "杜比视界", "臻彩", "臻彩max", "未删减",
        }
    )
    | DIRTY_CJK_NOISE_TOKENS
)
_DIR_TECH_RE = re.compile(r"^(?:\d{3,4}[pi]|\d{1,2}bit|\d{2,3}fps|dd[p+]?\d(?:\.\d)?|h\.?26[45])$", re.I)


@dataclass(frozen=True, slots=True)
class DirSegmentInfo:
    raw: str
    clean_title: str = ""
    alt_title: str = ""
    year: int | None = None
    season: int | None = None
    is_pure_season: bool = False
    is_multi_season: bool = False
    is_transparent: bool = False
    is_stop_root: bool = False
    path_type_hint: str | None = None
    embedded_tmdb_id: int | None = None
    embedded_media_type: str | None = None
    episode_group_id: str | None = None
    arc_key: str = ""


def is_residue_title(text: str | None) -> bool:
    """清洗后仅剩声道残渣/短数字/单字母不可作作品名（保留 86/24 与 1917/1923/2046/300 等片名）。"""
    cleaned = re.sub(r"[\s._\-]+", " ", str(text or "")).strip()
    if not cleaned:
        return True
    if cleaned in KNOWN_NUMERIC_SHORT_TITLES:
        return False
    if _RE_AUDIO_CH.fullmatch(cleaned):
        return True
    if re.fullmatch(r"\d+(?:\s+\d+)+", cleaned):
        return True
    if re.fullmatch(r"\d{1,2}", cleaned):
        return True
    if len(cleaned) == 1 and cleaned.isascii():
        return True
    return False


def media_type_from_path(*paths: str) -> str | None:
    """路径强先验：`/综艺/`、`/电视剧/`、`/电影/` 等分类目录定类型。"""
    for raw in paths:
        for seg in str(raw or "").replace("\\", "/").split("/"):
            key = seg.strip()
            if not key:
                continue
            for hint, media_type in PATH_TYPE_HINTS:
                if key == hint:
                    return media_type
    return None


def extract_dir_single_season(seg: str) -> tuple[int | None, bool]:
    """从单个目录段提取显式单季号；多季合集范围（1-5季全 / S01-S05）严格返回 (None, False)。"""
    raw = unescape_media_name(seg).strip()[:512]
    if not raw or is_multi_season_range_dir(raw):
        return None, False

    m_pure = _STRUCTURAL_DIR_RE.match(raw)
    if m_pure:
        if raw.lower().startswith("special"):
            return 0, True
        g = m_pure.group(1) or m_pure.group(2) or m_pure.group(3) or m_pure.group(4)
        sv = parse_cn_number(g) if g else None
        return sv, True

    m_pref = _STRUCTURAL_SEASON_PREFIX_RE.match(raw)
    if m_pref:
        g = m_pref.group(1) or m_pref.group(2) or m_pref.group(3) or m_pref.group(4)
        sv = parse_cn_number(g) if g else None
        if sv is not None:
            return sv, True

    m_emb = _RE_EMBEDDED_SINGLE_SEASON.search(raw)
    if m_emb:
        g = m_emb.group(1) or m_emb.group(2) or m_emb.group(3)
        sv = parse_cn_number(g) if g else None
        if sv is not None:
            return sv, False
    return None, False


def _clean_dir_tokens(text: str) -> tuple[str, str]:
    """将单个目录段拆为 `(中文优先主名, 外文别名)`，支持中韩/中日/中英双语目录（如 `信号 시그널`）。"""
    raw = strip_embedded_meta_tags(str(text or "")[:512])
    raw = _RE_RELEASE_GROUP_DIR.sub(" ", raw)
    raw = _RE_DIR_DECORATION.sub(" ", raw)
    raw = strip_collection_dir_suffix(raw)
    raw = strip_leading_platform_prefix(raw)
    try:
        from app.services.license_runtime import get_active_rules_tokens_fast

        extra_audio_noise, extra_title_prefixes = get_active_rules_tokens_fast()
    except Exception as exc:
        import logging

        logging.getLogger(__name__).debug("load signed rules tokens skipped: %s", exc)
        extra_audio_noise, extra_title_prefixes = frozenset(), ()
    for pref in extra_title_prefixes:
        if pref and raw.startswith(pref):
            raw = raw[len(pref):].lstrip(" ._-·:：[]【】()")
    for phrase in extra_audio_noise:
        if " " in phrase or "." in phrase or "-" in phrase:
            pat = r"(?<![A-Za-z0-9])" + r"[\s._\-]+".join(re.escape(part) for part in re.split(r"[\s._\-]+", phrase) if part) + r"(?![A-Za-z0-9])"
            raw = re.sub(pat, " ", raw, flags=re.I)
    raw = _RE_EMBEDDED_SINGLE_SEASON.sub(" ", raw)
    raw = _RE_PACK_DIR_KW.sub(" ", raw)
    raw = _RE_AUDIO_CH.sub(" ", raw)
    # 剥离年份（仅当前面有实质标题词时）
    m_yr = _RE_YEAR_IN_DIR.search(f" {raw} ")
    if m_yr:
        before_yr = raw[: max(0, m_yr.start() - 1)].strip(" ._-")
        if before_yr:
            raw = before_yr

    tokens = [t.strip(" -_·．,，、[]【】()（）!！?？'\"") for t in re.split(r"[\s._\-/+|]+", raw) if t.strip()]
    kept: list[str] = []
    for tok in tokens:
        if not tok:
            continue
        low = tok.lower()
        if low in _DIR_TECH_NOISE or low in extra_audio_noise or _DIR_TECH_RE.match(low):
            continue
        kept.append(tok)

    cjk_toks = [t for t in kept if _CJK_RE.search(t)]
    non_cjk_toks = [t for t in kept if not _CJK_RE.search(t)]
    if cjk_toks:
        return " ".join(cjk_toks).strip(), " ".join(non_cjk_toks).strip()
    return " ".join(kept).strip(), ""


def parse_dir_title(dir_name: str) -> str:
    """将目录名洗成干净主标题。"""
    rescued = rescue_obfuscated_bracket_title(unescape_media_name(dir_name))
    cleaned, _ = clean_anti_censorship_text(rescued)
    primary, _alt = _clean_dir_tokens(cleaned)
    return primary.strip()


def parse_dir_segment(seg: str, *, extra_skip: frozenset[str] = frozenset()) -> DirSegmentInfo:
    """解析单个目录层并判定其角色（止步根 / 透明包装 / 纯季目录 / 多季合集 / 作品目录）。"""
    raw = unescape_media_name(seg).strip()[:512]
    if not raw:
        return DirSegmentInfo(raw="", is_stop_root=True)

    embedded = extract_embedded_meta_tag("", raw)
    path_hint = media_type_from_path(raw)
    low = raw.lower()

    if is_stop_root_dir(raw) or low in extra_skip:
        return DirSegmentInfo(raw=raw, is_stop_root=True, path_type_hint=path_hint)

    if is_transparent_wrapper_dir(raw):
        return DirSegmentInfo(raw=raw, is_transparent=True)

    multi_season = is_multi_season_range_dir(raw)
    season, is_pure_season = extract_dir_single_season(raw)

    year: int | None = None
    m_yr_paren = _RE_YEAR_PAREN_IN_DIR.search(raw)
    if m_yr_paren:
        yv = int(m_yr_paren.group(1))
        if 1900 <= yv <= 2099:
            year = yv
    else:
        yr_matches = list(_RE_YEAR_IN_DIR.finditer(f" {raw} "))
        if yr_matches:
            # 纯四位年份片名目录（如 `1917` / `2001` / `2012` / `2046`）本身是片名，不是发行年
            if len(yr_matches) == 1 and re.fullmatch(r"(?:19|20)\d{2}", raw):
                year = None
            else:
                # 若目录名如 `1923 (2022)` 或 `1917 2019` 含多个 4 位年份，取最后一个作发行年
                yv = int(yr_matches[-1].group(1))
                if 1900 <= yv <= 2099:
                    year = yv

    if is_pure_season:
        return DirSegmentInfo(
            raw=raw,
            year=year,
            season=season,
            is_pure_season=True,
            embedded_tmdb_id=embedded.tmdb_id if embedded else None,
            embedded_media_type=embedded.media_type if embedded else None,
            episode_group_id=embedded.episode_group_id if embedded else None,
        )

    rescued = rescue_obfuscated_bracket_title(raw)
    cleaned_raw, _ = clean_anti_censorship_text(rescued)
    primary, alt = _clean_dir_tokens(cleaned_raw)

    if not primary or is_residue_title(primary):
        if low in STOP_ROOT_DIRS or low in extra_skip:
            return DirSegmentInfo(raw=raw, is_stop_root=True, path_type_hint=path_hint)
        # 清洗后仅剩噪声词的目录按透明包装穿透
        return DirSegmentInfo(raw=raw, year=year, is_transparent=True)

    if primary.lower() in STOP_ROOT_DIRS or primary.lower() in extra_skip:
        return DirSegmentInfo(raw=raw, is_stop_root=True, path_type_hint=path_hint)

    if _STRUCTURAL_DIR_RE.match(primary) or _STRUCTURAL_SEASON_PREFIX_RE.match(primary):
        return DirSegmentInfo(raw=raw, year=year, is_transparent=True)

    if is_transparent_wrapper_dir(primary):
        return DirSegmentInfo(raw=raw, year=year, is_transparent=True)

    return DirSegmentInfo(
        raw=raw,
        clean_title=primary,
        alt_title=alt,
        year=year,
        season=None if multi_season else season,
        is_multi_season=multi_season,
        embedded_tmdb_id=embedded.tmdb_id if embedded else None,
        embedded_media_type=embedded.media_type if embedded else None,
        episode_group_id=embedded.episode_group_id if embedded else None,
        arc_key=extract_arc_key(raw),
    )


def is_structural_or_library_dir(name: str, *, extra_skip: tuple[str, ...] = ()) -> bool:
    raw = str(name or "").strip()
    if not raw or "/" in raw or "\\" in raw:
        return True
    skip = STOP_ROOT_DIRS | {str(s).strip().lower() for s in extra_skip if str(s).strip()}
    if raw.lower() in skip or _STRUCTURAL_DIR_RE.match(raw) or is_transparent_wrapper_dir(raw):
        return True
    cleaned = re.sub(r"\s+", " ", _RE_DIR_DECORATION.sub(" ", raw)).strip(" ._-")
    if not cleaned:
        return True
    if cleaned.lower() in skip or _STRUCTURAL_DIR_RE.match(cleaned) or is_transparent_wrapper_dir(cleaned):
        return True
    return False


def work_title_from_parent(parent_rel: str, *, extra_skip: tuple[str, ...] = ()) -> str:
    """自内向外从父目录相对路径推出作品主名（穿透透明目录与纯季目录，遇分类/库目录止步）。"""
    parts = [p.strip() for p in str(parent_rel or "").replace("\\", "/").split("/") if p.strip()]
    if not parts:
        return ""
    skip = STOP_ROOT_DIRS | {str(s).strip().lower() for s in extra_skip if str(s).strip()}
    homophone = extract_homophone_dir_hint(parent_rel, skip_names=skip)
    if homophone:
        return homophone

    extra_set = frozenset(str(s).strip().lower() for s in extra_skip if str(s).strip())
    while parts:
        raw = parts.pop()
        info = parse_dir_segment(raw, extra_skip=extra_set)
        if info.is_stop_root:
            return ""
        if info.is_transparent or info.is_pure_season or not info.clean_title:
            continue
        # 若最内层是「英文/压制包+单季目录」且上一级是干净作品目录（如 `斗破苍穹 (2017)/Fights.Break.Sphere.S01.2160p`）
        if info.season is not None and not info.is_multi_season and parts:
            outer = parse_dir_segment(parts[-1], extra_skip=extra_set)
            if outer.clean_title and not outer.is_stop_root and not outer.is_transparent and not outer.is_pure_season:
                return outer.clean_title
        return info.clean_title
    return ""


def extract_parent_season_year(parent_dir: str = "", directory_title: str = "") -> tuple[int | None, int | None]:
    """自内向外提取父目录显式单季号与年份（严格跳过多季合集范围如 `1-5季全`）。"""
    season_found: int | None = None
    year_found: int | None = None
    for raw in (parent_dir, directory_title):
        if not raw:
            continue
        segs = [s.strip() for s in str(raw).replace("\\", "/").split("/") if s.strip()]
        for seg in reversed(segs):
            if is_stop_root_dir(seg):
                break
            if season_found is None:
                sv, _is_pure = extract_dir_single_season(seg)
                if sv is not None:
                    season_found = sv
            if year_found is None:
                m_yr = _RE_YEAR_IN_DIR.search(f" {seg} ")
                if m_yr:
                    yv = int(m_yr.group(1))
                    if 1900 <= yv <= 2099:
                        year_found = yv
    return season_found, year_found


def _split_ancestor_segments(parent_dir: str, grandparent_dir: str) -> list[str]:
    segs: list[str] = []
    if grandparent_dir:
        segs.extend(p.strip() for p in str(grandparent_dir).replace("\\", "/").split("/") if p.strip())
    if parent_dir:
        segs.extend(p.strip() for p in str(parent_dir).replace("\\", "/").split("/") if p.strip())
    return segs


def _should_split_raw_file_as_path(raw_file: str) -> bool:
    """判定带 `/` 的字符串是真实路径还是含斜杠的标题（如 `云初令 ... 【虞书欣/张云龙`）。"""
    if "/" not in raw_file:
        return False
    head, tail = raw_file.rsplit("/", 1)
    # 若斜杠位于未闭合括号内（如 `【虞书欣/张云龙` / `(A/B)`），视为标题内斜杠
    for open_ch, close_ch in (("【", "】"), ("[", "]"), ("（", "）"), ("(", ")")):
        if head.count(open_ch) > head.count(close_ch):
            return False
    # 若斜杠两侧带空格（双语标题 `葬送的芙莉莲 / Sousou no Frieren`），视为标题内斜杠
    if head.endswith(" ") and tail.startswith(" "):
        return False
    return True


def _merge_path_titles(
    file_ir: ParsedMedia,
    dir_title: str,
    dir_alt_title: str,
    *,
    directory_title: str,
    fallback_title: str,
) -> tuple[str, str, str]:
    # 自底向上融合：保留最内层高置信字段，外层仅补缺或合并中文主名
    merged_title = file_ir.clean_title
    merged_alt = file_ir.alt_title
    title_from = "name" if merged_title else "none"

    explicit_dir_title = work_title_from_parent(directory_title) if directory_title else ""
    if explicit_dir_title:
        if (
            not merged_alt
            and merged_title
            and normalize_title_key(merged_title) != normalize_title_key(explicit_dir_title)
            and not is_residue_title(merged_title)
            and not is_structural_or_library_dir(merged_title)
        ):
            merged_alt = merged_title
        merged_title = explicit_dir_title
        title_from = "dir"
    elif dir_title:
        file_has_cjk = bool(_CJK_RE.search(merged_title))
        dir_has_cjk = bool(_CJK_RE.search(dir_title))
        if (not merged_title or is_residue_title(merged_title) or is_structural_or_library_dir(merged_title)
                or (file_ir.is_extra and starts_with_extra_marker(merged_title))):
            merged_title = dir_title
            merged_alt = merged_alt or dir_alt_title
            title_from = "dir"
        elif (not file_has_cjk) and dir_has_cjk:
            # 单语外文/韩文/日文文件名自动合并父目录中文主名（如 `/信号 시그널 (2016)/Signal.E01.mkv`）
            if not merged_alt:
                merged_alt = merged_title
            merged_title = dir_title
            title_from = "dir"
        elif not merged_alt and dir_alt_title:
            merged_alt = dir_alt_title
    elif not merged_title and fallback_title:
        fb = work_title_from_parent(fallback_title)
        if fb:
            merged_title = fb
            title_from = "task"

    return merged_title, merged_alt, title_from


def parse_media_path(
    file_name: str,
    parent_dir: str = "",
    grandparent_dir: str = "",
    *,
    fallback_title: str = "",
    directory_title: str = "",
    sibling_names: Sequence[str] | None = None,
    treat_as_path: bool = True,
) -> ParsedMedia:
    """三层 MetaInfoPath 自底向上融合入口（file → parent → grandparent）。"""
    raw_file = str(file_name or "").strip().replace("\\", "/")
    eff_parent = str(parent_dir or "").strip()
    if treat_as_path and _should_split_raw_file_as_path(raw_file):
        head_part, leaf_file = raw_file.rsplit("/", 1)
        eff_parent = f"{eff_parent}/{head_part}".strip("/") if eff_parent else head_part
    else:
        leaf_file = raw_file

    ancestors = _split_ancestor_segments(eff_parent, grandparent_dir)
    is_disc_struct, ancestors, is_iso_file = detect_disc_structure_anchor(ancestors, leaf_file)

    # 先自内向外扫描目录链，提取最高置信的目录作品名、单季号、年份、透明标记与内嵌 TMDB 标签
    dir_season: int | None = None
    dir_year: int | None = None
    dir_title: str = ""
    dir_alt_title: str = ""
    dir_embedded_tid: int | None = None
    dir_embedded_mt: str | None = None
    dir_group_id: str | None = None
    dir_arc_key: str = ""
    saw_transparent = False
    year_from_root_dir = False
    has_pure_season_dir = False

    homophone_hint = extract_homophone_dir_hint(eff_parent, skip_names=STOP_ROOT_DIRS) if eff_parent else ""

    for seg in reversed(ancestors):
        info = parse_dir_segment(seg)
        if info.is_stop_root:
            break
        if info.is_transparent:
            saw_transparent = True
            if dir_year is None and info.year is not None:
                dir_year = info.year
            continue
        if info.embedded_tmdb_id is not None and dir_embedded_tid is None:
            dir_embedded_tid = info.embedded_tmdb_id
            dir_embedded_mt = info.embedded_media_type
        if info.episode_group_id and not dir_group_id:
            dir_group_id = info.episode_group_id
        if info.arc_key and not dir_arc_key:
            dir_arc_key = info.arc_key
        if info.is_pure_season:
            has_pure_season_dir = True
            if dir_season is None and info.season is not None:
                dir_season = info.season
            if dir_year is None and info.year is not None:
                dir_year = info.year
            continue
        # 命中作品目录：记录最内层作品目录主名、别名与年份；外层多季范围绝不覆写内层单季号
        if dir_season is None and info.season is not None and not info.is_multi_season:
            dir_season = info.season
        if dir_year is None and info.year is not None:
            dir_year = info.year
            if not has_pure_season_dir:
                year_from_root_dir = True
        if not dir_title and info.clean_title:
            dir_title = info.clean_title
            dir_alt_title = info.alt_title
            # 若最内层是单季压制包目录，允许再看一层确认外层作品目录
            if info.season is not None and not info.is_multi_season:
                continue
            break
        if dir_title and info.clean_title:
            # 内层英文单季压制包提供季号和别名，外层中文作品目录提供主名。
            if not _CJK_RE.search(dir_title) and _CJK_RE.search(info.clean_title):
                dir_alt_title, dir_title = dir_title, info.clean_title
            break

    if homophone_hint:
        dir_title = homophone_hint

    # 解析文件层（双通道自动分流）
    if is_anime(leaf_file, eff_parent):
        file_ir = parse_anime_name(leaf_file, parent_dir=eff_parent)
    else:
        file_ir = parse_video_name(leaf_file, parent_dir=eff_parent, parent_year_hint=dir_year)

    # 无目录元数据可合并时复用不可变结果，避免重复归一化和复制整个 ParsedMedia。
    if (not ancestors and not is_disc_struct and not is_iso_file and not directory_title
            and file_ir.clean_title and file_ir.raw_name == file_name):
        return file_ir

    merged_title, merged_alt, title_from = _merge_path_titles(
        file_ir, dir_title, dir_alt_title, directory_title=directory_title, fallback_title=fallback_title
    )

    # 季号融合：文件显式季 > 最内层单季目录 > 外层（绝不覆写内层）
    merged_season = file_ir.season
    merged_season_from_dir = False
    merged_has_explicit_season = file_ir.has_explicit_season
    if merged_season is None and dir_season is not None and not file_ir.is_extra and not file_ir.is_special:
        merged_season = dir_season
        merged_season_from_dir = True
        merged_has_explicit_season = True

    # 年份融合：文件层优先，目录层补缺
    merged_year = file_ir.year if file_ir.year is not None else dir_year
    eff_year_from_root = bool(file_ir.year is None and dir_year is not None and year_from_root_dir)

    # 媒体类型补充（若父目录含显式季号且文件非 extra，判 tv）
    merged_media_type = file_ir.media_type_hint
    if not file_ir.is_extra and merged_media_type is None and merged_season is not None:
        merged_media_type = "tv"

    merged_tid = file_ir.embedded_tmdb_id or dir_embedded_tid
    merged_emt = file_ir.embedded_media_type or dir_embedded_mt
    merged_gid = file_ir.episode_group_id or dir_group_id
    merged_arc = file_ir.arc_key or dir_arc_key

    # 仅凭作品年份不能把剧集改成电影。孤立的 01 在有电影目录或续集片名证据时才视作序号。
    if (dir_title and dir_year and merged_season is None and file_ir.ep_start == 1
            and strip_known_media_ext(leaf_file) == "01" and merged_emt != "tv"
            and not has_pure_season_dir and not is_disc_struct and not is_iso_file):
        path_type = media_type_from_path(*ancestors)
        lone_sequel = (
            path_type is None and re.search(r"[\u4e00-\u9fff][2-9]$", dir_title)
            and not any(is_multi_season_range_dir(seg) or _RE_PACK_DIR_KW.search(seg) for seg in ancestors)
            and not any(strip_known_media_ext(n) not in ("01", "") for n in sibling_names or ())
        )
        if merged_emt == "movie" or path_type == "movie" or lone_sequel:
            merged_media_type = "movie"
            file_ir = file_ir.with_updates(ep_start=None, abs_ep=None, has_explicit_episode=False)

    disc_early, file_ir, merged_media_type = apply_disc_structure_override(
        file_ir, is_disc_struct=is_disc_struct, is_iso_file=is_iso_file, raw_file_name=file_name,
        dir_title=dir_title, dir_alt_title=dir_alt_title, dir_year=dir_year,
        merged_title=merged_title, merged_alt=merged_alt, merged_year=merged_year,
        merged_media_type=merged_media_type, merged_season=merged_season, saw_transparent=saw_transparent,
        merged_tid=merged_tid, merged_emt=merged_emt, merged_gid=merged_gid,
        title_from=title_from, normalize_fn=normalize_title_key,
    )
    if disc_early is not None:
        return disc_early  # type: ignore[return-value]

    return file_ir.with_updates(
        raw_name=str(file_name or ""),
        clean_title=merged_title,
        alt_title=merged_alt,
        normalized_key=normalize_title_key(merged_title),
        media_type_hint=merged_media_type,
        year=merged_year,
        season=merged_season,
        is_transparent_dir=saw_transparent,
        embedded_tmdb_id=merged_tid,
        embedded_media_type=merged_emt,
        episode_group_id=merged_gid,
        has_explicit_season=merged_has_explicit_season,
        season_from_dir=merged_season_from_dir,
        year_from_root_dir=eff_year_from_root,
        title_from=title_from,
        arc_key=merged_arc,
        cleaned_name=file_ir.cleaned_name or merged_title,
    )


__all__ = [
    "DirSegmentInfo",
    "extract_dir_single_season",
    "extract_parent_season_year",
    "is_residue_title",
    "is_structural_or_library_dir",
    "media_type_from_path",
    "parse_dir_segment",
    "parse_dir_title",
    "parse_media_path",
    "work_title_from_parent",
]
