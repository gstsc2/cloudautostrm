"""统一媒体技术标签提取引擎（监控整理 / 追剧任务 / MagicRename 三方共用，零 DB 依赖）。

解决历史痛点：
1. 监控整理与追剧任务变量口径不统一，说明文档 / AI 写的 `{hdr}`、`{screen_size}`、`{video_codec}`、
   `{fps}`、`{effect}`、`{edition}`、`{videoFormat}`、`{media_tags}` 在监控整理中此前直接 KeyError 失效；
2. 精准区分多版本技术标签（DV / DV.HDR / HDR10+ / HDR / HLG / SDR、60fps / 120fps、2160p / 1080p、
   REMUX / BluRay / WEB-DL、H265 / H264 / AV1、TrueHD.Atmos / DDP.Atmos / DTS-HD.MA、制作组等），
   让 HDR / SDR / 杜比视界等多版本在重命名后天然分开、互不覆盖；
3. 提供 MoviePilot 风格的 `{media_tags}` 自动组合标签，开箱即用。
"""

from __future__ import annotations

import os
import re
from typing import Any

# 分辨率（含 4K / UHD 归一化）
_RE_RES_8K = re.compile(r"(?<![A-Za-z0-9])(?:4320p|8k)(?![A-Za-z0-9])", re.I)
_RE_RES_4K = re.compile(r"(?<![A-Za-z0-9])(?:2160p|4k|uhd)(?![A-Za-z0-9])", re.I)
_RE_RES_1080 = re.compile(r"(?<![A-Za-z0-9])1080[pi](?![A-Za-z0-9])", re.I)
_RE_RES_720 = re.compile(r"(?<![A-Za-z0-9])720[pi](?![A-Za-z0-9])", re.I)
_RE_RES_576 = re.compile(r"(?<![A-Za-z0-9])576[pi](?![A-Za-z0-9])", re.I)
_RE_RES_480 = re.compile(r"(?<![A-Za-z0-9])480[pi](?![A-Za-z0-9])", re.I)

# 动态范围 / 色彩特效（精准区分 DV / HDR10+ / HDR / HLG / HDRVivid / SDR）
_RE_DV = re.compile(
    r"(?:(?<![A-Za-z0-9])(?:dv|dovi|dolby[\s._\-]*vision)(?![A-Za-z0-9])|杜比视界)",
    re.I,
)
_RE_HDR10_PLUS = re.compile(r"(?<![A-Za-z0-9])hdr10(?:\+|plus)(?![A-Za-z0-9])", re.I)
_RE_HDR_VIVID = re.compile(r"(?:(?<![A-Za-z0-9])hdr[\s._\-]*vivid(?![A-Za-z0-9])|菁彩HDR|臻彩)", re.I)
_RE_HDR10 = re.compile(r"(?<![A-Za-z0-9])hdr10(?![A-Za-z0-9+])", re.I)
_RE_HDR_GENERIC = re.compile(r"(?<![A-Za-z0-9])hdr(?![A-Za-z0-9])", re.I)
_RE_HLG = re.compile(r"(?<![A-Za-z0-9])hlg(?![A-Za-z0-9])", re.I)
_RE_SDR = re.compile(r"(?<![A-Za-z0-9])sdr(?![A-Za-z0-9])", re.I)
_RE_3D_HSBS = re.compile(r"(?<![A-Za-z0-9])(?:3d[\s._\-]*)?h[\s._\-]*sbs(?![A-Za-z0-9])", re.I)
_RE_3D_HTAB = re.compile(r"(?<![A-Za-z0-9])(?:3d[\s._\-]*)?h[\s._\-]*(?:tab|ou)(?![A-Za-z0-9])", re.I)
_RE_3D = re.compile(r"(?<![A-Za-z0-9])3d(?![A-Za-z0-9])", re.I)

# 帧率与色深
_RE_FPS = re.compile(r"(?<![A-Za-z0-9])(24|25|30|48|50|60|120)[\s._\-]*fps(?![A-Za-z0-9])", re.I)
_RE_FPS_CN = re.compile(r"(?<![0-9])(60|120)帧")
_RE_BIT_DEPTH = re.compile(r"(?<![A-Za-z0-9])(8|10|12)[\s._\-]*bit(?![A-Za-z0-9])", re.I)
_RE_HI10P = re.compile(r"(?<![A-Za-z0-9])hi10p(?![A-Za-z0-9])", re.I)

# 片源 / 版本
_SOURCE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![A-Za-z0-9])remux(?![A-Za-z0-9])", re.I), "REMUX"),
    (re.compile(r"(?<![A-Za-z0-9])(?:uhd[\s._\-]*)?blu[\s._\-]*ray(?![A-Za-z0-9])", re.I), "BluRay"),
    (re.compile(r"(?<![A-Za-z0-9])bdrip(?![A-Za-z0-9])", re.I), "BDRip"),
    (re.compile(r"(?<![A-Za-z0-9])brrip(?![A-Za-z0-9])", re.I), "BRRip"),
    (re.compile(r"(?<![A-Za-z0-9])web[\s._\-]*dl(?![A-Za-z0-9])", re.I), "WEB-DL"),
    (re.compile(r"(?<![A-Za-z0-9])webrip(?![A-Za-z0-9])", re.I), "WEBRip"),
    (re.compile(r"(?<![A-Za-z0-9])hdtv(?![A-Za-z0-9])", re.I), "HDTV"),
    (re.compile(r"(?<![A-Za-z0-9])dvdrip(?![A-Za-z0-9])", re.I), "DVDRip"),
    (re.compile(r"(?<![A-Za-z0-9])hdrip(?![A-Za-z0-9])", re.I), "HDRip"),
)
_RE_IMAX = re.compile(r"(?<![A-Za-z0-9])imax(?![A-Za-z0-9])", re.I)
_RE_HQ = re.compile(r"(?<![A-Za-z0-9])hq(?![A-Za-z0-9])", re.I)

# 视频编码
_VCODEC_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![A-Za-z0-9])(?:h\.?265|x265|hevc)(?![A-Za-z0-9])", re.I), "H265"),
    (re.compile(r"(?<![A-Za-z0-9])(?:h\.?264|x264|avc)(?![A-Za-z0-9])", re.I), "H264"),
    (re.compile(r"(?<![A-Za-z0-9])av1(?![A-Za-z0-9])", re.I), "AV1"),
    (re.compile(r"(?<![A-Za-z0-9])vp9(?![A-Za-z0-9])", re.I), "VP9"),
    (re.compile(r"(?<![A-Za-z0-9])vc-?1(?![A-Za-z0-9])", re.I), "VC1"),
)

# 音频编码 & 声道
_RE_ATMOS = re.compile(r"(?:(?<![A-Za-z0-9])atmos(?![A-Za-z0-9])|杜比全景声)", re.I)
_RE_TRUEHD = re.compile(r"(?<![A-Za-z0-9])truehd(?![A-Za-z0-9])", re.I)
_RE_DTS_HD_MA = re.compile(r"(?<![A-Za-z0-9])dts[\s._\-]*hd(?:[\s._\-]*ma)?(?![A-Za-z0-9])", re.I)
_RE_DTS_X = re.compile(r"(?<![A-Za-z0-9])dts[\s._\-]*x(?![A-Za-z0-9])", re.I)
_RE_DTS = re.compile(r"(?<![A-Za-z0-9])dts(?![A-Za-z0-9])", re.I)
_RE_DDP = re.compile(r"(?<![A-Za-z0-9])(?:ddp|dd\+|e-?ac-?3|ddpa)(?=\d|\b|[^A-Za-z0-9])", re.I)
_RE_DD = re.compile(r"(?<![A-Za-z0-9])(?:dd|ac-?3)(?=\d|\b|[^A-Za-z0-9])", re.I)
_RE_FLAC = re.compile(r"(?<![A-Za-z0-9])flac(?![A-Za-z0-9])", re.I)
_RE_AAC = re.compile(r"(?<![A-Za-z0-9])aac(?=\d|\b|[^A-Za-z0-9])", re.I)
_RE_OPUS = re.compile(r"(?<![A-Za-z0-9])opus(?![A-Za-z0-9])", re.I)
_RE_LPCM = re.compile(r"(?<![A-Za-z0-9])l?pcm(?![A-Za-z0-9])", re.I)
_RE_AUDIO_CH = re.compile(r"(?<![A-Za-z0-9])(7\.1|5\.1|2\.0|2\.1|1\.0)(?![A-Za-z0-9])")

# 制作组：紧跟技术词后的 `-GROUP`
_RE_RELEASE_GROUP = re.compile(
    r"(?:2160p|1080[pi]|720p|4k|uhd|hdr10\+?|hdr|sdr|dv|dovi|h\.?26[45]|x26[45]|hevc|avc|av1|"
    r"web[\s._\-]*dl|webrip|blu[\s._\-]*ray|remux|bdrip|hdtv|aac|ac3|ddp\d?(?:\.\d)?|truehd|atmos|dts(?:-hd)?|flac|10bit|60fps)"
    r"[\s._]*-([A-Za-z0-9@]{2,24})(?=$|[\s._\])）】])",
    re.I,
)
_GROUP_STOPWORDS = frozenset({"dl", "hd", "ma", "x", "ray", "rip", "web", "hdr", "sdr", "dv", "10bit", "8bit", "60fps"})

# 语言/字幕常见中文标签
_SUBTITLE_HINTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"简繁英双?字|中英双字|中英字幕"), "中英字幕"),
    (re.compile(r"简繁中字|简繁字幕|简繁"), "简繁字幕"),
    (re.compile(r"内封中字|内嵌中字|特效中字|中文字幕|中字"), "中字"),
    (re.compile(r"(?<![A-Za-z])(?:chs|cht)(?![A-Za-z])", re.I), "中字"),
)
_LANG_HINTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"国粤双语"), "国粤双语"),
    (re.compile(r"国英双语"), "国英双语"),
    (re.compile(r"国日双语"), "国日双语"),
    (re.compile(r"双语"), "双语"),
    (re.compile(r"国语配音|国语"), "国语"),
    (re.compile(r"粤语"), "粤语"),
)


def extract_media_tags(file_name: str) -> dict[str, str]:
    """从原始文件名提取全套标准化技术标签（同时提供标准名与 MoviePilot 兼容别名）。"""
    raw = str(file_name or "").strip()
    base, ext = os.path.splitext(raw)
    if not base:
        base = raw

    # 1. 分辨率
    screen_size = ""
    if _RE_RES_8K.search(base):
        screen_size = "4320p"
    elif _RE_RES_4K.search(base):
        screen_size = "2160p"
    elif _RE_RES_1080.search(base):
        screen_size = "1080p"
    elif _RE_RES_720.search(base):
        screen_size = "720p"
    elif _RE_RES_576.search(base):
        screen_size = "576p"
    elif _RE_RES_480.search(base):
        screen_size = "480p"

    # 2. 动态范围 / 色彩特效（HDR / SDR / DV / HDR10+ / HLG 精准分开）
    hdr_parts: list[str] = []
    has_dv = bool(_RE_DV.search(base))
    if has_dv:
        hdr_parts.append("DV")
    if _RE_HDR10_PLUS.search(base):
        hdr_parts.append("HDR10+")
    elif _RE_HDR_VIVID.search(base):
        hdr_parts.append("HDRVivid")
    elif _RE_HDR10.search(base):
        hdr_parts.append("HDR10")
    elif _RE_HDR_GENERIC.search(base):
        hdr_parts.append("HDR")
    elif _RE_HLG.search(base):
        hdr_parts.append("HLG")
    elif not has_dv and _RE_SDR.search(base):
        hdr_parts.append("SDR")

    effect_parts = list(hdr_parts)
    if _RE_3D_HSBS.search(base):
        effect_parts.append("3D.HSBS")
    elif _RE_3D_HTAB.search(base):
        effect_parts.append("3D.HTAB")
    elif _RE_3D.search(base):
        effect_parts.append("3D")
    hdr = ".".join(hdr_parts)
    effect = ".".join(effect_parts)

    # 3. 帧率 & 色深
    fps = ""
    m_fps = _RE_FPS.search(base)
    if m_fps:
        fps = f"{m_fps.group(1)}fps"
    else:
        m_fps_cn = _RE_FPS_CN.search(base)
        if m_fps_cn:
            fps = f"{m_fps_cn.group(1)}fps"

    bit_depth = ""
    m_bit = _RE_BIT_DEPTH.search(base)
    if m_bit:
        bit_depth = f"{m_bit.group(1)}bit"
    elif _RE_HI10P.search(base):
        bit_depth = "10bit"

    # 4. 片源 / 版本
    source = ""
    for pat, label in _SOURCE_PATTERNS:
        if pat.search(base):
            source = label
            break
    edition_parts: list[str] = []
    if _RE_IMAX.search(base):
        edition_parts.append("IMAX")
    if source:
        edition_parts.append(source)
    if _RE_HQ.search(base) and "HQ" not in edition_parts:
        edition_parts.append("HQ")
    edition = ".".join(edition_parts)

    # 5. 视频编码
    video_codec = ""
    for pat, label in _VCODEC_PATTERNS:
        if pat.search(base):
            video_codec = label
            break

    # 6. 音频编码 & 声道
    has_atmos = bool(_RE_ATMOS.search(base))
    audio_base = ""
    if _RE_TRUEHD.search(base):
        audio_base = "TrueHD"
    elif _RE_DTS_HD_MA.search(base):
        audio_base = "DTS-HD.MA"
    elif _RE_DTS_X.search(base):
        audio_base = "DTS-X"
    elif _RE_DDP.search(base):
        audio_base = "DDP"
    elif _RE_DTS.search(base):
        audio_base = "DTS"
    elif _RE_FLAC.search(base):
        audio_base = "FLAC"
    elif _RE_DD.search(base):
        audio_base = "AC3"
    elif _RE_AAC.search(base):
        audio_base = "AAC"
    elif _RE_OPUS.search(base):
        audio_base = "Opus"
    elif _RE_LPCM.search(base):
        audio_base = "PCM"

    if has_atmos:
        audio_codec = f"{audio_base}.Atmos" if audio_base else "Atmos"
    else:
        audio_codec = audio_base

    m_ch = _RE_AUDIO_CH.search(base)
    audio_channels = m_ch.group(1) if m_ch else ""

    # 7. 制作组
    release_group = ""
    m_grp = _RE_RELEASE_GROUP.search(base)
    if m_grp:
        cand = m_grp.group(1).strip()
        if cand and cand.lower() not in _GROUP_STOPWORDS and not cand.isdigit():
            release_group = cand

    # 8. 字幕 & 语言
    subtitle_language = ""
    for pat, label in _SUBTITLE_HINTS:
        if pat.search(base):
            subtitle_language = label
            break
    language = ""
    for pat, label in _LANG_HINTS:
        if pat.search(base):
            language = label
            break

    # 9. MoviePilot 风格自动组合格式标签（保证 HDR/SDR/杜比/3D/双语/帧率/分辨率多版本彻底分开）
    core_parts: list[str] = []
    for item in (screen_size, edition or source, effect, fps, bit_depth, video_codec, audio_codec, audio_channels):
        if item and item not in core_parts:
            core_parts.append(item)
    if language in ("国粤双语", "国英双语", "国日双语", "双语") and language not in core_parts:
        core_parts.append(language)
    media_tags = ".".join(core_parts)

    full_parts = list(core_parts)
    if release_group and release_group not in full_parts:
        full_parts.append(release_group)
    tags_dot = ".".join(full_parts)
    tags_space = " ".join(full_parts)

    other_parts = [x for x in (effect, fps, bit_depth) if x]
    other = ".".join(other_parts)

    container = ext.lstrip(".").lower() if ext else ""
    orig_base_dot = re.sub(r"\.+", ".", re.sub(r"\s+", ".", base.strip())).strip(".")

    return {
        # 标准变量（对齐 /docs#tmdb-variables）
        "screen_size": screen_size,
        "resolution": screen_size,
        "source": source,
        "edition": edition,
        "hdr": hdr,
        "dynamic_range": hdr,
        "video_dynamic_range": hdr,
        "effect": effect,
        "fps": fps,
        "frame_rate": fps,
        "bit_depth": bit_depth,
        "color_depth": bit_depth,
        "video_codec": video_codec,
        "audio_codec": audio_codec,
        "audio_channels": audio_channels,
        "release_group": release_group,
        "container": container,
        "language": language,
        "subtitle_language": subtitle_language,
        "other": other,
        # MoviePilot 常用驼峰别名（AI 按 MP 习惯写模板时 100% 自动识别）
        "videoFormat": screen_size,
        "videoCodec": video_codec,
        "audioCodec": audio_codec,
        "resourceTeam": release_group,
        "resourcePix": screen_size,
        "videoRange": hdr,
        # 自动汇总标签（MP 风格全自动保留格式，HDR/SDR/杜比自然分开）
        "media_tags": media_tags,
        "media_tags_suffix": f".{media_tags}" if media_tags else "",
        "tags": tags_dot,
        "tags_dot": tags_dot,
        "tags_space": tags_space,
        "orig": raw,
        "orig_base": base,
        "orig_base_dot": orig_base_dot,
    }


def merge_media_tags(guessit_tags: dict[str, Any] | None, file_name: str) -> dict[str, str]:
    """合并 extract_media_tags 与 Guessit 提取结果：精准 HDR/SDR/DV/FPS 优先，缺失项用 Guessit 补位。"""
    extracted = extract_media_tags(file_name)
    if not isinstance(guessit_tags, dict):
        return extracted
    merged = dict(extracted)
    for k, v in guessit_tags.items():
        val = str(v or "").strip()
        if not val:
            continue
        # 对于精确提取的动态范围/编码/组合标签以 extracted 为准，其它空字段由 guessit 补齐
        if not merged.get(k):
            merged[k] = val
    # 重建 tags_dot / tags_space，确保包含 HDR/SDR/DV/FPS
    if extracted["tags_dot"]:
        merged["tags_dot"] = extracted["tags_dot"]
        merged["tags"] = extracted["tags_dot"]
        merged["tags_space"] = extracted["tags_space"]
    if extracted["media_tags"]:
        merged["media_tags"] = extracted["media_tags"]
        merged["media_tags_suffix"] = extracted["media_tags_suffix"]
    return merged


def template_tmdb_id(tmdb_id: int | str | None) -> str:
    return str(int(tmdb_id)) if tmdb_id and str(tmdb_id).isdigit() and int(tmdb_id) > 0 else ""


def escape_tmdb_id_wrapper(template: str) -> str:
    """让 format_map 把 {tmdbid-{tmdb_id}} 的外层花括号当作字面量。"""
    return re.sub(r"(?<!\{)\{(tmdbid[=-]\{tmdb_id\})\}", r"{{\1}}", template, flags=re.I)


def clean_rendered_filename(name: str, *, ext: str = "") -> str:
    """清理模板渲染后的多余分隔符、空括号与连续点号，保留扩展名。"""
    s = str(name or "").strip()
    if not s:
        return ""
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", s)
    s = re.sub(r"\[tmdbid[=-]\]|\{tmdbid[=-]\}", "", s, flags=re.I)
    s = re.sub(r"[\(（]\s*[\)）]|\[\s*\]", "", s)
    s = re.sub(r"\.+\s*-\s+", " - ", s)
    s = re.sub(r"\s*\.\s*", ".", s)
    s = re.sub(r"\.{2,}", ".", s)
    s = re.sub(r"\s*-\s*(?=\.)", "", s)
    s = re.sub(r"\s{2,}", " ", s).strip(" .-")
    norm_ext = ext if (not ext or ext.startswith(".")) else f".{ext}"
    if norm_ext and not s.lower().endswith(norm_ext.lower()):
        s = f"{s.rstrip('. ')}{norm_ext}"
    return s


def detect_disguised_iso_ext(header_bytes: bytes) -> str:
    """校验伪装 `.iso` 文件头魔数：若实为 Matroska/MP4 容器返回还原后缀（`.mkv`/`.mp4`），真蓝光镜像返回 `""`。"""
    if not header_bytes or len(header_bytes) < 12:
        return ""
    if header_bytes[:4] == b"\x1a\x45\xdf\xa3":
        return ".mkv"
    if header_bytes[4:8] == b"ftyp":
        return ".mp4"
    # 真蓝光 ISO9660/UDF 镜像在 0x8001 处含 CD001 / BEA01，绝不误改后缀
    return ""


def hdr_bucket_for_coexist(file_name: str) -> str:
    """为「同集多动态范围版本共存」开关计算动态范围分桶（dv / hdr / sdr / ""）。"""
    tags = extract_media_tags(file_name)
    hdr = str(tags.get("hdr") or "").upper()
    if "DV" in hdr:
        return "dv"
    if "HDR" in hdr or "HLG" in hdr:
        return "hdr"
    if "SDR" in hdr:
        return "sdr"
    return ""
