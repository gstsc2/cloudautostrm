"""轻量无状态技术标签提取与画质评分（单遍预编译正则，微秒级，供双通道共享）。"""

from __future__ import annotations

from dataclasses import dataclass
import re

_RE_RES_8K = re.compile(r"(?<![A-Za-z0-9])(?:4320p|8k)(?![A-Za-z0-9])", re.I)
_RE_RES_4K = re.compile(r"(?<![A-Za-z0-9])(?:2160p|4k|uhd|3840\s*[x×]\s*2160)(?![A-Za-z0-9])", re.I)
_RE_RES_1080 = re.compile(r"(?<![A-Za-z0-9])(?:1080[pi]|1920\s*[x×]\s*1080)(?![A-Za-z0-9])", re.I)
_RE_RES_720 = re.compile(r"(?<![A-Za-z0-9])(?:720[pi]|1280\s*[x×]\s*720)(?![A-Za-z0-9])", re.I)
_RE_RES_576 = re.compile(r"(?<![A-Za-z0-9])576[pi](?![A-Za-z0-9])", re.I)
_RE_RES_480 = re.compile(r"(?<![A-Za-z0-9])480[pi](?![A-Za-z0-9])", re.I)

_RE_DV = re.compile(r"(?:(?<![A-Za-z0-9])(?:dv|dovi|dolby[\s._\-]*vision)(?![A-Za-z0-9])|杜比视界)", re.I)
_RE_HDR10_PLUS = re.compile(r"(?<![A-Za-z0-9])hdr10(?:\+|plus)(?![A-Za-z0-9])", re.I)
_RE_HDR_VIVID = re.compile(r"(?:(?<![A-Za-z0-9])hdr[\s._\-]*vivid(?![A-Za-z0-9])|菁彩HDR|臻彩(?:MAX|视听)?|帧享)", re.I)
_RE_HDR10 = re.compile(r"(?<![A-Za-z0-9])hdr10(?![A-Za-z0-9+])", re.I)
_RE_HDR_GENERIC = re.compile(r"(?<![A-Za-z0-9])hdr(?![A-Za-z0-9])", re.I)
_RE_HLG = re.compile(r"(?<![A-Za-z0-9])hlg(?![A-Za-z0-9])", re.I)
_RE_SDR = re.compile(r"(?<![A-Za-z0-9])sdr(?![A-Za-z0-9])", re.I)

_SOURCE_PATTERNS: tuple[tuple[re.Pattern[str], str, int], ...] = (
    (re.compile(r"(?<![A-Za-z0-9])remux(?![A-Za-z0-9])", re.I), "REMUX", 140),
    (re.compile(r"(?<![A-Za-z0-9])(?:uhd[\s._\-]*)?blu[\s._\-]*ray(?![A-Za-z0-9])", re.I), "BluRay", 120),
    (re.compile(r"(?<![A-Za-z0-9])web[\s._\-]*dl(?![A-Za-z0-9])", re.I), "WEB-DL", 90),
    (re.compile(r"(?<![A-Za-z0-9])bdrip(?![A-Za-z0-9])", re.I), "BDRip", 85),
    (re.compile(r"(?<![A-Za-z0-9])webrip(?![A-Za-z0-9])", re.I), "WEBRip", 75),
    (re.compile(r"(?<![A-Za-z0-9])hdtv(?![A-Za-z0-9])", re.I), "HDTV", 60),
    (re.compile(r"(?<![A-Za-z0-9])hdrip(?![A-Za-z0-9])", re.I), "HDRip", 50),
    (re.compile(r"(?<![A-Za-z0-9])dvdrip(?![A-Za-z0-9])", re.I), "DVDRip", 30),
)

_VCODEC_PATTERNS: tuple[tuple[re.Pattern[str], str, int], ...] = (
    (re.compile(r"(?<![A-Za-z0-9])av1(?![A-Za-z0-9])", re.I), "AV1", 40),
    (re.compile(r"(?<![A-Za-z0-9])(?:h\.?265|x265|hevc)(?![A-Za-z0-9])", re.I), "H265", 35),
    (re.compile(r"(?<![A-Za-z0-9])(?:h\.?264|x264|avc)(?![A-Za-z0-9])", re.I), "H264", 20),
    (re.compile(r"(?<![A-Za-z0-9])vp9(?![A-Za-z0-9])", re.I), "VP9", 20),
)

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

# 篇章主干（供 Tier 4 平铺多篇章分桶与分割放送防洗版）
_RE_CN_ARC = re.compile(
    r"(?:^|[\s._\-\[\(（【/])([\u4e00-\u9fff]{2,8}篇(?:[\-_—][\u4e00-\u9fff]{2,8})?)(?=$|[\s._\-\]\)）】/0-9])"
)
_ARC_IGNORE_WORDS = frozenset({"番外篇", "特别篇", "总集篇", "先导篇", "前传篇", "完结篇", "精选篇"})


@dataclass(frozen=True, slots=True)
class TechProfile:
    quality_tier: str = ""
    quality_score: int = 0
    codec: str = ""
    hdr: str = ""
    audio: str = ""
    source_tag: str = ""


def extract_tech_profile(text: str) -> TechProfile:
    """提取分辨率/编码/HDR/音频/来源及统一质量评分（0..1000）。"""
    base = str(text or "")
    if not base:
        return TechProfile()
    score = 0
    quality_tier = ""
    if _RE_RES_8K.search(base):
        quality_tier, score = "4320p", 500
    elif _RE_RES_4K.search(base):
        quality_tier, score = "2160p", 400
    elif _RE_RES_1080.search(base):
        quality_tier, score = "1080p", 300
    elif _RE_RES_720.search(base):
        quality_tier, score = "720p", 200
    elif _RE_RES_576.search(base):
        quality_tier, score = "576p", 120
    elif _RE_RES_480.search(base):
        quality_tier, score = "480p", 100

    hdr_parts: list[str] = []
    has_dv = bool(_RE_DV.search(base))
    if has_dv:
        hdr_parts.append("DV")
        score += 60
    if _RE_HDR10_PLUS.search(base):
        hdr_parts.append("HDR10+")
        score += 50
    elif _RE_HDR_VIVID.search(base):
        hdr_parts.append("HDRVivid")
        score += 45
    elif _RE_HDR10.search(base):
        hdr_parts.append("HDR10")
        score += 40
    elif _RE_HDR_GENERIC.search(base):
        hdr_parts.append("HDR")
        score += 35
    elif _RE_HLG.search(base):
        hdr_parts.append("HLG")
        score += 25
    elif not has_dv and _RE_SDR.search(base):
        hdr_parts.append("SDR")
        score += 10
    hdr = ".".join(hdr_parts)

    source_tag = ""
    for pat, label, bonus in _SOURCE_PATTERNS:
        if pat.search(base):
            source_tag = label
            score += bonus
            break

    codec = ""
    for pat, label, bonus in _VCODEC_PATTERNS:
        if pat.search(base):
            codec = label
            score += bonus
            break

    has_atmos = bool(_RE_ATMOS.search(base))
    audio_base = ""
    if _RE_TRUEHD.search(base):
        audio_base, score = "TrueHD", score + 50
    elif _RE_DTS_HD_MA.search(base):
        audio_base, score = "DTS-HD.MA", score + 45
    elif _RE_DTS_X.search(base):
        audio_base, score = "DTS-X", score + 45
    elif _RE_DDP.search(base):
        audio_base, score = "DDP", score + 30
    elif _RE_DTS.search(base):
        audio_base, score = "DTS", score + 25
    elif _RE_FLAC.search(base):
        audio_base, score = "FLAC", score + 35
    elif _RE_DD.search(base):
        audio_base, score = "AC3", score + 15
    elif _RE_AAC.search(base):
        audio_base, score = "AAC", score + 10
    elif _RE_OPUS.search(base):
        audio_base, score = "Opus", score + 15

    if has_atmos:
        audio = f"{audio_base}.Atmos" if audio_base else "Atmos"
        score += 25
    else:
        audio = audio_base

    return TechProfile(
        quality_tier=quality_tier,
        quality_score=min(1000, score),
        codec=codec,
        hdr=hdr,
        audio=audio,
        source_tag=source_tag,
    )


def extract_arc_key(text: str | None) -> str:
    """提取中文番剧/剧集篇章副标题主干（如 `立志篇`/`游郭篇`/`千年血战篇-相克谭`），忽略特别篇通用词。"""
    s = str(text or "").strip()
    if not s or "篇" not in s:
        return ""
    for m in _RE_CN_ARC.finditer(s):
        cand = m.group(1).strip()
        if cand and cand not in _ARC_IGNORE_WORDS and len(cand) >= 3:
            return cand
    return ""


__all__ = ["TechProfile", "extract_arc_key", "extract_tech_profile"]
