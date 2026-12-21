"""Only parse source markers. No guessing from unlabelled technical numbers."""
from __future__ import annotations

from dataclasses import dataclass
import re
import unicodedata

from app.services.media_parser import parse_cn_number, trad_to_simp
from app.services.media_parser._video_markers import (
    RE_ANIME_DASH_EP, RE_EP_CN, RE_MULTI_EP_CN, RE_SE_ALT, RE_SEASON_CN, RE_TITLE_SEASON_DOT_EP, RES_NUMBERS,
)
from app.services.media_parser.video_channel import _RE_EN_VARIANT_AFTER_SE, _RE_SPECIAL_TAG_NUM
from app.services.variety_engine.calendar import valid_date

_EP = re.compile(
    r"(?<![a-z0-9])(?:s(\d{1,3})[ ._-]*)?ep?[ ._]?(\d{1,8})"
    r"(?:\s*(?:[-~～–至到]\s*(?:ep?)?|ep?)(\d{1,8})(?![a-z0-9]))?", re.I,
)
_BRACKET_EP = re.compile(r"\[(\d{1,4})(?:v\d)?\]", re.I)
_NUMBERED_FILE = re.compile(r"^(\d{2})(?:[._ -](?:4K|8K|1080p|2160p))?\.(?:mkv|mp4|avi|ts)$", re.I)
_FRACTION = re.compile(r"(?<![a-z0-9])(?:s\d{1,3})?ep?\d{1,4}\.5(?![a-z0-9])", re.I)
_SEASON = re.compile(r"(?<![a-z0-9])s(?:eason)?[ ._-]*(\d{1,3})(?!\d)", re.I)
_YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
_DV = re.compile(r"(?<![a-z])(?:dovi|dv|dolby[ ._-]*vision)(?![a-z])", re.I)
_HDR = re.compile(r"(?<![a-z])(?:hdr(?:10\+?)?|hlg)(?![a-z])", re.I)


@dataclass(frozen=True, slots=True)
class Markers:
    name: str
    season: int | None
    token: str
    start: int | None
    end: int | None
    hdr: str
    has_year: bool
    problem: str = ""

    @property
    def encoded_date(self) -> int | None:
        if self.start and 10101 <= self.start <= 123189:
            mmdd, suffix = divmod(self.start, 100)
            if 1 <= suffix <= 89 and valid_date(mmdd):
                return mmdd
        return None


def normalize(text: str) -> str:
    leaf = text.replace("\\", "/").rsplit("/", 1)[-1].strip()
    return trad_to_simp(unicodedata.normalize("NFKC", leaf))


def seasons(text: str) -> set[int]:
    found = {int(m[1]) for m in _SEASON.finditer(text)}
    found.update(n for m in RE_SEASON_CN.finditer(text) if (n := parse_cn_number(m[1])) is not None)
    return found


def _other_markers(name: str, season_set: set[int]) -> list[tuple[str, int, int | None]]:
    if special := _RE_SPECIAL_TAG_NUM.search(name):
        number = next((n for n in special.groups() if n and n.isdecimal()), None)
        if number:
            season_set.add(0)
            return [(special[0], int(number), None)]
        return []
    if "期" in name or "综艺" in name:
        return []
    if (dot := RE_TITLE_SEASON_DOT_EP.match(name)) and re.search(r"[\u4e00-\u9fff]", dot[1]):
        season_set.add(int(dot[2]))
        return [(dot[0][len(dot[1]):], int(dot[3]), None)]
    # Require release-group context before accepting otherwise unlabelled numbers.
    if "[" in name and "]" in name:
        tags = list(_BRACKET_EP.finditer(name)) if name.count("[") >= 2 else []
        if name.startswith("[") or "新番" in name:
            tags.extend(RE_ANIME_DASH_EP.finditer(name))
        return [(tag[0], int(tag[1]), None) for tag in tags
                if tag.start() > 0 and int(tag[1]) not in RES_NUMBERS and not 1900 <= int(tag[1]) <= 2099]
    return []


def extract(name: str, *, numbered_files: bool = False) -> Markers:
    season_set = seasons(name)
    variant = _RE_EN_VARIANT_AFTER_SE.search(name)
    pairs = []
    for m in _EP.finditer(name):
        after = name[m.end():m.end() + 1]
        if after.isascii() and after.isalnum() and not (variant and variant.start(1) == m.end()):
            continue
        pairs.append((m[0], int(m[2]), int(m[3]) if m[3] else None))
    for m in RE_SE_ALT.finditer(name):
        if len(m[2]) <= 2 and not re.match("[A-Za-z]", name[m.end():m.end() + 1]):
            season_set.add(int(m[1]))
            pairs.append((m[0], int(m[2]), None))
    pairs.extend((m[0], parse_cn_number(m[1]), None) for m in RE_EP_CN.finditer(name))
    pairs.extend((m[0], int(m[1]), int(m[2])) for m in RE_MULTI_EP_CN.finditer(name))
    if not pairs:
        pairs = _other_markers(name, season_set)
    if not pairs and numbered_files and (numbered := _NUMBERED_FILE.fullmatch(name)):
        pairs = [(numbered[1], int(numbered[1]), None)]
    raw, start, end = pairs[0] if pairs else ("", None, None)
    problem = ""
    if len(season_set) > 1 or len({pair[1:] for pair in pairs}) > 1:
        problem = "multiple_coordinates"
        start = end = None
    if start == 0 or (end is not None and not 0 <= end - start <= 200):
        problem = "invalid_range"
        start = end = None
    if fraction := _FRACTION.search(name):
        raw, problem = fraction[0], "fractional_episode"
        start = end = None
    hdr = "hdr" if _HDR.search(name) else "sdr"
    if _DV.search(name):
        hdr = "hdr_dv" if hdr == "hdr" else "dv"
    sn = next(iter(season_set)) if len(season_set) == 1 else None
    return Markers(name, sn, raw, start, end, hdr, bool(_YEAR.search(name)), problem)
