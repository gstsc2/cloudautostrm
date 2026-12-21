"""cloudautostrm 唯一无状态媒体文件名识别与 5 级定季引擎（100% 纯函数，零 DB/网盘/网络 I/O）。"""

from __future__ import annotations

from collections.abc import Sequence
import re

from app.services.media_parser._dirty_dict import RE_QUALITY_CHAIN, is_promo_tag
from app.services.media_parser.anime_channel import is_anime, parse_anime_name
from app.services.media_parser.info_path import (
    DirSegmentInfo,
    extract_dir_single_season,
    extract_parent_season_year,
    is_residue_title,
    is_structural_or_library_dir,
    media_type_from_path,
    parse_dir_segment,
    parse_dir_title,
    parse_media_path as _parse_media_path,
    work_title_from_parent,
)
from app.services.media_parser.normalizers import (
    NO_VOTE_DIR_KEYWORDS,
    clean_anti_censorship_text,
    extract_homophone_dir_hint,
    extract_roman_or_english_season,
    has_anti_censor_obfuscation,
    is_multi_season_range_dir,
    is_no_vote_collection_dir,
    normalize_title_key,
    parse_cn_number,
    rescue_obfuscated_bracket_title,
    should_unwrap_single_wrapper_dir,
    strip_anime_release_prefixes,
    strip_collection_dir_suffix,
    strip_leading_platform_prefix,
    trad_to_simp,
    unescape_media_name,
)
from app.services.media_parser.season_resolver import (
    DirEpisodeSummary,
    SeasonDecision,
    convert_absolute_episode,
    extract_existing_dest_episodes,
    resolve_season_batch,
    resolve_season_single,
    summarize_directory_episodes,
)
from app.services.media_parser.types import (
    ARCHIVE_EXTS,
    PATH_TYPE_HINTS,
    ParsedMedia,
    STOP_ROOT_DIRS,
    SUBTITLE_EXTS,
    TRANSPARENT_WRAPPER_DIRS,
    VIDEO_EXTS,
    VIDEO_EXTS_WITH_CAS,
    is_archive_filename,
    is_stop_root_dir,
    is_subtitle_filename,
    is_transparent_wrapper_dir,
    is_video_ext,
    is_video_filename,
)
from app.services.media_parser.video_channel import parse_video_name
from app.services.media_parser.words_bridge import (
    EmbeddedMetaTag,
    OffsetWordResult,
    apply_mpv2_offset_rules,
    apply_mpv2_offset_word,
    extract_embedded_meta_tag,
    safe_eval_ep_expr,
    strip_embedded_meta_tags,
)

_TITLE_YEAR = re.compile(r"(?<=[\s._-])(?:19|20)\d{2}(?=$|[\s._-])")


def _has_title_noise(title: str) -> bool:
    return bool(RE_QUALITY_CHAIN.search(title) or is_promo_tag(title) or is_residue_title(title))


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
    """对标题残留发行信息的番剧结果，复核常规影视通道。"""
    parsed = _parse_media_path(
        file_name, parent_dir, grandparent_dir, fallback_title=fallback_title,
        directory_title=directory_title, sibling_names=sibling_names, treat_as_path=treat_as_path,
    )
    if (
        parsed.channel != "anime" or parsed.title_from != "name"
        or parsed.is_special or parsed.is_extra or parsed.is_pack
    ):
        return parsed

    trapped_year = _TITLE_YEAR.search(parsed.clean_title) if parsed.year is None else None
    if not trapped_year and not _has_title_noise(parsed.clean_title):
        return parsed
    video = parse_video_name(file_name, parent_dir=parent_dir)
    if (
        not video.normalized_key or video.normalized_key not in parsed.normalized_key
        or video.normalized_key == parsed.normalized_key or _has_title_noise(video.clean_title)
        or video.is_extra or video.is_special
        or (trapped_year and video.year != int(trapped_year[0]))
        or (parsed.year and video.year and parsed.year != video.year)
    ):
        return parsed
    if parsed.ep_start is not None or parsed.season is not None:
        return parsed.with_updates(clean_title=video.clean_title, cleaned_name=video.cleaned_name,
                                   normalized_key=video.normalized_key, year=video.year or parsed.year)
    # 保留路径融合得到的目录年份、内嵌 ID 和分组信息。
    return video.with_updates(
        year=video.year or parsed.year, year_from_root_dir=parsed.year_from_root_dir and video.year is None,
        embedded_tmdb_id=parsed.embedded_tmdb_id, embedded_media_type=parsed.embedded_media_type,
        episode_group_id=parsed.episode_group_id, is_transparent_dir=parsed.is_transparent_dir,
        arc_key=video.arc_key or parsed.arc_key,
    )


# 统一简洁别名
parse_media = parse_media_path

__all__ = [
    "ARCHIVE_EXTS",
    "DirEpisodeSummary",
    "DirSegmentInfo",
    "EmbeddedMetaTag",
    "NO_VOTE_DIR_KEYWORDS",
    "OffsetWordResult",
    "PATH_TYPE_HINTS",
    "ParsedMedia",
    "STOP_ROOT_DIRS",
    "SUBTITLE_EXTS",
    "SeasonDecision",
    "TRANSPARENT_WRAPPER_DIRS",
    "VIDEO_EXTS",
    "VIDEO_EXTS_WITH_CAS",
    "apply_mpv2_offset_rules",
    "apply_mpv2_offset_word",
    "clean_anti_censorship_text",
    "convert_absolute_episode",
    "extract_dir_single_season",
    "extract_embedded_meta_tag",
    "extract_existing_dest_episodes",
    "extract_homophone_dir_hint",
    "extract_parent_season_year",
    "extract_roman_or_english_season",
    "has_anti_censor_obfuscation",
    "is_anime",
    "is_archive_filename",
    "is_multi_season_range_dir",
    "is_no_vote_collection_dir",
    "is_residue_title",
    "is_stop_root_dir",
    "is_structural_or_library_dir",
    "is_subtitle_filename",
    "is_transparent_wrapper_dir",
    "is_video_ext",
    "is_video_filename",
    "media_type_from_path",
    "normalize_title_key",
    "parse_anime_name",
    "parse_cn_number",
    "parse_dir_segment",
    "parse_dir_title",
    "parse_media",
    "parse_media_path",
    "parse_video_name",
    "rescue_obfuscated_bracket_title",
    "resolve_season_batch",
    "resolve_season_single",
    "safe_eval_ep_expr",
    "should_unwrap_single_wrapper_dir",
    "strip_anime_release_prefixes",
    "strip_collection_dir_suffix",
    "strip_embedded_meta_tags",
    "strip_leading_platform_prefix",
    "summarize_directory_episodes",
    "trad_to_simp",
    "unescape_media_name",
    "work_title_from_parent",
]
