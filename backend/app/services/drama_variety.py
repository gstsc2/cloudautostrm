"""只读证据，不生成可写的整集槽位。

① 预览采样、② 搜源解析、③ 换链核验读取角色和分段。
④ 转存快照、⑤ 媒体库进度仅附加展示证据，不影响齐集/自动完结。
⑥ 洗版、⑦ 跨盘复制/对账、⑧ 115 补集仍使用严格正片判断，禁止分段授权写入。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import re

from app.services.library_episode_dedup import _extract_version_and_part
from app.services.media_parser import is_video_filename
from app.services.media_parser._video_markers import RE_VARIETY_EXTRA, RE_VARIETY_PERIOD as _PERIOD
from app.services.media_parser.normalizers import parse_cn_number

_DERIVATIVE = re.compile(
    r"加更|纯享|純享|幕后|幕後|预告|預告|花絮|彩蛋|先导|先導|样片|樣片|片花|特辑|番外|"
    r"特别篇|未播|精编|抢鲜|抢先|超前企划|衍生|特典|花字版|"
    rf"{RE_VARIETY_EXTRA.pattern}|"
    r"(?<![a-z0-9])(?:plus|trailer|teaser|sample|bonus|extras?|pv|cm|promo|preview)(?![a-z0-9])", re.I,
)
_PART = {"上": "upper", "中": "middle", "下": "lower"}
_SEASON = re.compile(r"第\s*([零〇一二三四五六七八九十百两\d]{1,3})\s*季|(?:Season[ ._-]*|(?<![a-z])S)(\d{1,3})(?!\d)", re.I)


_PACK = re.compile(
    r"附前.+季|全.+季|季合集|S\d+\s*[-~～至到]\s*S?\d+|"
    r"第?\s*[零〇一二三四五六七八九十百两\d]+\s*季?\s*[-~～至到、&+]\s*第?\s*[零〇一二三四五六七八九十百两\d]+\s*季", re.I,
)


def season_pack(name):
    return bool(_PACK.search(name))


def uncertain_part(name):
    hints = re.findall(r"(?:[期集]|E\d+)[\s._：:（(-]*([上中下])", _PERIOD.sub("期", name), re.I)
    return bool(hints and (part_of(name) != _PART[hints[0]] or len(set(hints)) > 1))


def part_of(name):
    return _PART.get(_extract_version_and_part(name)[1])


def period_of(name):
    match = _PERIOD.search(name)
    return parse_cn_number(match[1]) if match else None


def role(name):
    # 剧集/电影片名中的“幕后”不代表综艺衍生内容。带期号的文件始终全词扫描。
    scanned = name if period_of(name) else re.sub(r"^幕[后後](?=[\u4e00-\u9fff]{2,}(?:[. _-]|$))", "", name)
    if _DERIVATIVE.search(scanned) or re.search(r"^幕[后後](?:制作|采访|花絮|纪录|特辑)", name):
        return "derivative"
    if period_of(name) or re.search(r"S\d+E\d+|第\s*\d+\s*[集话話]", name, re.I):
        return "primary"
    return "insufficient"


@dataclass(frozen=True)
class Period:
    name: str
    season: int | None
    season_source: str
    episode: int
    part: str | None
    version_tag: str | None


def excluded(name, directories=()):
    return any(role(text) == "derivative" for text in (name, *directories) if text)


def preview_excluded(preview, name):
    paths = getattr(preview, "sample_directories", None) or {}
    roots = getattr(preview, "root_dir_names", None) or []
    return excluded(name, paths.get(name, roots if len(roots) == 1 else []))


def period_evidence(name, directories=()):
    episode = period_of(name)
    if not episode or not is_video_filename(name) or excluded(name, directories) or uncertain_part(name):
        return None
    seasons = set()
    source = "unconfirmed"
    for text, label in [(d, "root_dir_inherited") for d in directories] + [(name, "file_explicit")]:
        if not text or season_pack(text):
            continue
        for match in _SEASON.finditer(text):
            seasons.add(parse_cn_number(match[1] or match[2]))
            source = label
    if len(seasons) > 1:
        source = "ambiguous"
    season = next(iter(seasons)) if len(seasons) == 1 else None
    return Period(name, season, source, episode, part_of(name), "沉浸版" if "沉浸版" in name else None)


def preview_periods(preview):
    paths = getattr(preview, "sample_directories", None) or {}
    roots = getattr(preview, "root_dir_names", None) or []
    fallback = roots if len(roots) == 1 else []
    latest = getattr(preview, "latest_video", None)
    names = [*(getattr(preview, "sample_names", None) or ()), getattr(latest, "name", ""), *paths]
    rows = []
    for name in dict.fromkeys(names):
        if name and (row := period_evidence(name, paths.get(name, fallback))):
            rows.append(row)
    return rows


def target_periods(rows, season, episode=None, part=None):
    matches = [r for r in rows if (not episode or r.episode == episode) and (not part or r.part == part)]
    return [r for r in matches if r.season == season] or matches


def segment_evidence(files):
    result = {}
    for name, folders in files:
        row = period_evidence(name, folders)
        if row and row.part:
            result[row.season, row.episode, row.part, row.version_tag] = {
                **asdict(row), "role": "primary", "period_complete": None,
            }
    return list(result.values())
