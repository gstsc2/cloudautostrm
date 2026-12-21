"""Signed schema-2 community metadata. Only exact, literal keys are accepted."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import logging
import os
import re
from types import MappingProxyType
from typing import Any, Iterable, Mapping

from app.core.version import APP_VERSION

logger = logging.getLogger(__name__)

_RISK_DRIVES = frozenset({
    "115", "123pan", "cloud189", "cloud139", "quark", "uc", "baidu", "aliyun", "xunlei", "guangya", "openlist",
})
_RISK_BOUNDS = {
    "default_rps_x100": (15, 600),
    "default_concurrency": (1, 6),
    "rate_limit_cooldown_sec": (5, 300),
    "risk_cooldown_sec": (30, 1800),
    "write_per_min": (1, 60),
    "write_per_hour": (5, 600),
    "daily_share_limit": (1, 500),
    "recent_ip_history_min": (0, 1440),
    "min_ephemeral_protect_sec": (600, 86400),
}


def _tv(key, title, aliases, season=1, offset=0, end=9999, *, tmdb_id=None):
    rule = dict(id=key, canonical_title=title, aliases=aliases, media_type="tv",
                target_season=season, episode_offset=offset, min_ep=1, max_ep=end)
    if tmdb_id:
        rule["tmdb_id"] = tmdb_id
    return rule


BUILTIN_RULES_BUNDLE: dict[str, Any] = {
    "schema": 2,
    "version": f"builtin-{APP_VERSION}",
    "issued_at": "2026-12-14T00:00:00Z",
    "updated_at": "2026-12-16T00:00:00Z",
    "extra_audio_noise_tokens": [
        "DDP 5 1", "DDP 7 1", "AAC 2 0", "AC3 5 1", "DTS 5 1",
        "x265.10bit", "FLACx2", "AACx2", "Hi10p", "Ma10p", "BDRip",
    ],
    "extra_title_prefixes": ["[新番连载]", "[周更番剧]", "[国漫4K]"],
    "drive_risk_hints": {"123pan": {"min_ephemeral_protect_sec": 21600}},
    "anime_subgroups": [
        "ANi", "LoliHouse", "Sakurato", "喵萌奶茶屋", "织梦字幕组", "漫猫字幕组", "千夏字幕组",
        "诸神字幕组", "北宇治字幕组", "极影字幕社", "动漫国字幕组", "幻樱字幕组", "风车字幕组",
        "雪飘工作室", "澄空学园", "华盟字幕社", "SweetSub", "VCB-Studio", "ReinForce",
        "Moozzi2", "Lilith-Raws", "NC-Raws", "Baha", "GM-Team", "悠哈璃羽字幕社", "爱恋字幕社",
        "天月動漫字幕組", "桜都字幕组", "轻之国度", "漫游字幕组", "豌豆字幕组", "星空字幕组",
        "黑白字幕组", "动音漫影", "绿茶字幕组", "萝莉屋", "KitaujiSub", "DHR動研字幕組",
        "FLsnow", "KTXP", "DMG", "KissSub", "Airota", "CASO", "HYSUB", "YMDR",
        "SubsPlease", "Erai-raws", "HorribleSubs", "Ohys-Raws", "Leopard-Raws", "Zero-Raws",
    ],
    "pt_release_groups": [
        "MTeam", "FRDS", "CMCT", "WiKi", "TTG", "Beast", "CHD", "OurBits", "Pter", "ADWeb",
        "HHWEB", "HDS", "HDSky", "CHDBits", "HDChina", "HDC", "HDPter", "HDT", "MWeb",
        "DreamHD", "FROGWeb", "PTerWEB", "PTHome", "TnP",
    ],
    "anime_identify_rules": [
        _tv("bleach-tybw-p1", "死神 千年血战篇",
            ["BLEACH 千年血战篇", "BLEACH Thousand-Year Blood War", "死神 千年血战篇 第一部"], end=13, tmdb_id=30984),
        _tv("bleach-tybw-p2", "死神 千年血战篇",
            ["BLEACH 千年血战篇-诀别谭-", "死神 千年血战篇 诀别谭", "BLEACH Thousand-Year Blood War The Separation",
             "死神 千年血战篇 Part 2"], offset=13, end=13, tmdb_id=30984),
        _tv("bleach-tybw-p3", "死神 千年血战篇",
            ["BLEACH 千年血战篇-相克谭-", "死神 千年血战篇 相克谭", "BLEACH Thousand-Year Blood War The Conflict",
             "死神 千年血战篇 Part 3"], offset=26, end=14, tmdb_id=30984),
        _tv("kimetsu-train", "鬼灭之刃", ["鬼灭之刃 无限列车篇", "鬼滅の刃 無限列車編"], 2, end=7),
        _tv("kimetsu-district", "鬼灭之刃", ["鬼灭之刃 游郭篇", "鬼滅の刃 遊郭編"], 3, end=11),
        _tv("kimetsu-sword", "鬼灭之刃", ["鬼灭之刃 锻刀村篇", "鬼滅の刃 刀鍛冶の里編"], 4, end=11),
        _tv("kimetsu-pillar", "鬼灭之刃", ["鬼灭之刃 柱训练篇", "鬼滅の刃 柱稽古編"], 5, end=8),
        _tv("titan-final", "进击的巨人", ["进击的巨人 The Final Season", "Attack on Titan The Final Season",
                                      "进击的巨人 最终季"], 4, end=16),
        _tv("titan-final-p2", "进击的巨人", ["进击的巨人 The Final Season Part 2", "进击的巨人 最终季 Part 2",
                                         "Attack on Titan The Final Season Part 2"], 4, 16, 12),
        _tv("jujutsu-past", "咒术回战", ["咒术回战 怀玉·玉折", "呪術廻戦 懐玉・玉折"], 2, end=5),
        _tv("jujutsu-shibuya", "咒术回战", ["咒术回战 涩谷事变", "呪術廻戦 渋谷事変"], 2, 5, 18),
        _tv("kaguya-ultra", "辉夜大小姐想让我告白", ["辉夜大小姐想让我告白 超级浪漫", "辉夜大小姐想让我告白 Ultra Romantic",
                                           "Kaguya-sama Love is War Ultra Romantic"], 3, end=13),
        _tv("frieren", "葬送的芙莉莲", ["葬送のフリーレン", "Sousou no Frieren", "Frieren Beyond Journey's End"]),
        _tv("apothecary", "药屋少女的呢喃", ["药师少女的独语", "薬屋のひとりごと", "The Apothecary Diaries"]),
        _tv("one-piece", "海贼王", ["航海王", "ONE PIECE", "ワンピース"]),
        _tv("conan", "名侦探柯南", ["名探偵コナン", "Detective Conan", "Case Closed"]),
        _tv("mortal", "凡人修仙传", ["凡人修仙传 年番", "A Record of a Mortal's Journey to Immortality"]),
        _tv("renegade", "仙逆", ["仙逆 年番", "Renegade Immortal"]),
        _tv("swallowed", "吞噬星空", ["吞噬星空 年番", "Swallowed Star"]),
    ],
    "obfuscated_aliases": [
        {"alias": "Y隐.瞒.之.事", "canonical_title": "隐瞒之事", "tmdb_id": 254364, "media_type": "tv", "year": 2026},
        {"alias": "隐.瞒.之.事", "canonical_title": "隐瞒之事", "tmdb_id": 254364, "media_type": "tv", "year": 2026},
        {"alias": "隐M之事", "canonical_title": "隐瞒之事", "tmdb_id": 254364, "media_type": "tv", "year": 2026},
        {"alias": "戴M子的猫", "canonical_title": "戴帽子的猫", "tmdb_id": 1117898, "media_type": "movie", "year": 2026},
        {"alias": "D帽子的猫", "canonical_title": "戴帽子的猫", "tmdb_id": 1117898, "media_type": "movie", "year": 2026},
        {"alias": "捕.雨.者", "canonical_title": "捕雨者", "tmdb_id": 1692422, "media_type": "movie", "year": 2026},
        {"alias": "B捕.雨.者", "canonical_title": "捕雨者", "tmdb_id": 1692422, "media_type": "movie", "year": 2026},
        {"alias": "庆Y年", "canonical_title": "庆余年", "tmdb_id": 95850, "media_type": "tv", "year": 2019},
        {"alias": "Q庆.余.年", "canonical_title": "庆余年", "tmdb_id": 95850, "media_type": "tv", "year": 2019},
        {"alias": "K狂.飙", "canonical_title": "狂飙", "tmdb_id": 218230, "media_type": "tv", "year": 2023},
        {"alias": "F繁.花", "canonical_title": "繁花", "tmdb_id": 129608, "media_type": "tv", "year": 2023},
    ],
}


_OBFUSCATED_ALIAS_FIELDS = frozenset({"alias", "canonical_title", "tmdb_id", "media_type", "year"})
_RE_OBF_EXTRA_SEPS = re.compile(r"[|｜＊*~、丶丿丨!@#$%^&+]+")
_RE_OBF_EXPLICIT_YEAR = re.compile(r"(?<![0-9A-Za-z])((?:19|20)\d{2})(?![0-9A-Za-z])")
_RE_OBF_EXPLICIT_TMDB = re.compile(
    r"(?:\{\[[^\]]*tmdbid\s*=\s*(\d{1,10})[^\]]*\]\}|[\{\[\(（]\s*tmdb(?:id)?[\s\-_:=]+(?:(?:tv|movie)[\s\-_:=]+)?(\d{1,10})\s*[\}\]\）\)])",
    re.I,
)
_RE_OBF_MEDIA_TAIL = re.compile(
    r"(?:\.(?:mkv|mp4|avi|ts|iso|mov|wmv|flv|webm|strm))?$"
    r"|(?:[\s._\-(\[【（]+(?:(?:19|20)\d{2}|S\d{1,2}(?:E\d{1,4})?|E[Pp]?\d{1,4}|第\s*\d{1,4}\s*[集话話期季]|更新至.*|全\s*\d+\s*[集话話期]|4K|2160[pP]|1080[pP]|720[pP]|WEB-?DL|HDR\d*|DV|H\.?26[45]|x26[45]|tmdbid\b|tmdb\b).*)$",
    re.I,
)
_RE_EPISODE_ONLY_NAME = re.compile(
    r"^(?:S\d{1,2}E\d{1,4}|E[Pp]?\d{1,4}|第?\s*\d{1,4}\s*[集话話期]?|正片|全集|\d{1,4})$",
    re.I,
)


@dataclass(frozen=True, slots=True)
class ObfuscatedAliasRule:
    alias: str
    canonical_title: str
    tmdb_id: int | None = None
    media_type: str = "tv"
    year: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "alias": self.alias,
            "canonical_title": self.canonical_title,
            "tmdb_id": self.tmdb_id,
            "media_type": self.media_type,
            "year": self.year,
        }

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)


@dataclass(frozen=True, slots=True)
class AnimeIdentifyRule:
    id: str
    canonical_title: str
    tmdb_id: int | None
    media_type: str
    target_season: int
    episode_offset: int
    min_ep: int
    max_ep: int


@dataclass(frozen=True, slots=True)
class CompiledCommunityRules:
    version: str
    payload_hash: str
    subgroup_fold_set: frozenset[str]
    pt_release_groups: frozenset[str]
    aliases: Mapping[str, AnimeIdentifyRule]
    noise_tokens: frozenset[str]
    title_prefixes: tuple[str, ...]
    drive_risk_hints: Mapping[str, Mapping[str, int]] = field(default_factory=lambda: MappingProxyType({}))
    tg_web_channels: tuple[str, ...] = ()
    tg_web_disabled_channels: tuple[str, ...] = ()
    obfuscated_aliases: Mapping[str, ObfuscatedAliasRule] = field(default_factory=lambda: MappingProxyType({}))


def valid_tg_channel(value: str) -> bool:
    import re

    reserved = {"joinchat", "c", "addstickers", "addlist", "proxy", "socks", "share", "iv", "s", "login", "dl", "bot"}
    return bool(re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", value)) and value.lower() not in reserved


def _channels(raw):
    names = _strings(raw)
    if len(names) > 32 or not all(map(valid_tg_channel, names)):
        raise ValueError("Invalid public channel list")
    return names


def _text(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 256 or not value.isprintable():
        raise ValueError("Invalid rules string")
    return value.strip()


def _strings(items):
    if not isinstance(items, list):
        raise ValueError("Expected a string list")
    return tuple(_text(s) for s in items)


def _number(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError("Invalid rules integer")
    return value


def _compile_risk_hints(raw):
    if not isinstance(raw, dict):
        raise ValueError("Expected drive_risk_hints object")
    result = {}
    for drive, hints in raw.items():
        if drive not in _RISK_DRIVES or not isinstance(hints, dict):
            raise ValueError("Invalid risk hint drive or settings")
        if hints.keys() - _RISK_BOUNDS.keys():
            raise ValueError("Unknown drive risk hint")
        result[drive] = MappingProxyType({k: _number(v, *_RISK_BOUNDS[k]) for k, v in hints.items()})
    return MappingProxyType(result)


def _reject_floats(value):
    if isinstance(value, float):
        raise ValueError("Fractional numbers are forbidden")
    if isinstance(value, (list, dict)):
        for child in (value.values() if isinstance(value, dict) else value):
            _reject_floats(child)


def _compile_rule(item):
    if not isinstance(item, dict) or item.get("media_type", "tv") != "tv":
        raise ValueError("Expected a TV rule")
    title = _text(item.get("canonical_title"))
    if "/" in title or "\\" in title:
        raise ValueError("Invalid canonical title")
    first = _number(item.get("min_ep", 1), 1, 99999)
    return AnimeIdentifyRule(
        id=_text(item.get("id")), canonical_title=title, media_type="tv",
        tmdb_id=_number(item["tmdb_id"], 1, 2147483647) if "tmdb_id" in item else None,
        target_season=_number(item.get("target_season", 1), 1, 99),
        episode_offset=_number(item.get("episode_offset", 0), 1 - first, 99999),
        min_ep=first, max_ep=_number(item.get("max_ep", 99999), first, 99999),
    )


def _normalize_obfuscated_key(text: str) -> str:
    from app.services.media_parser.normalizers import normalize_title_key

    cleaned = _RE_OBF_EXTRA_SEPS.sub("", str(text or ""))
    return normalize_title_key(cleaned).casefold()


def _compile_obfuscated_aliases(raw: Any) -> Mapping[str, ObfuscatedAliasRule]:
    if raw is None:
        return MappingProxyType({})
    if not isinstance(raw, list) or len(raw) > 256:
        raise ValueError("Invalid obfuscated_aliases")
    table: dict[str, ObfuscatedAliasRule] = {}
    for item in raw:
        if not isinstance(item, dict) or (item.keys() - _OBFUSCATED_ALIAS_FIELDS):
            raise ValueError("Invalid obfuscated alias entry")
        alias = _text(item.get("alias"))
        title = _text(item.get("canonical_title"))
        if "/" in title or "\\" in title:
            raise ValueError("Invalid canonical title")
        media_type = item.get("media_type", "tv")
        if media_type not in ("tv", "movie"):
            raise ValueError("Invalid obfuscated alias media_type")
        tmdb_id = _number(item["tmdb_id"], 1, 2147483647) if item.get("tmdb_id") is not None else None
        year = _number(item["year"], 1900, 2200) if item.get("year") is not None else None
        key = _normalize_obfuscated_key(alias)
        if not key:
            raise ValueError("Empty obfuscated alias key")
        rule = ObfuscatedAliasRule(
            alias=alias,
            canonical_title=title,
            tmdb_id=tmdb_id,
            media_type=media_type,
            year=year,
        )
        existing = table.get(key)
        if existing is not None and (
            existing.canonical_title,
            existing.tmdb_id,
            existing.media_type,
            existing.year,
        ) != (rule.canonical_title, rule.tmdb_id, rule.media_type, rule.year):
            raise ValueError("Conflicting obfuscated alias")
        table.setdefault(key, rule)
    return MappingProxyType(table)


def canonical_rules_payload(bundle: dict[str, Any]) -> bytes:
    return json.dumps(bundle, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def compile_community_rules(bundle: dict[str, Any], previous: CompiledCommunityRules | None = None) -> CompiledCommunityRules:
    """Validate the entire payload before publishing any indexes."""
    from app.services.media_parser.normalizers import normalize_title_key

    if not isinstance(bundle, dict) or type(bundle.get("schema")) is not int or bundle["schema"] != 2:
        raise ValueError("Unsupported schema")
    version = _text(bundle.get("version"))
    risk_hints = _compile_risk_hints(bundle.get("drive_risk_hints", {}))
    encoded = canonical_rules_payload(bundle)
    if len(encoded) > 9000:
        raise ValueError("Rules payload too large")
    digest = hashlib.sha256(encoded).hexdigest()
    if previous and (previous.version, previous.payload_hash) == (version, digest):
        return previous
    _reject_floats(bundle)
    for field in ("updated_at", "issued_at"):
        if field in bundle:
            _text(bundle[field])
    groups = frozenset(s.casefold() for s in _strings(bundle.get("anime_subgroups", [])))
    releases = frozenset(s.casefold() for s in _strings(bundle.get("pt_release_groups", [])))
    items = bundle.get("anime_identify_rules", [])
    if not isinstance(items, list):
        raise ValueError("Invalid identify rules")
    aliases = {}
    ids = set()
    for item in items:
        rule = _compile_rule(item)
        if rule.id in ids or not item.get("aliases"):
            raise ValueError("Missing aliases or duplicate rule ID")
        ids.add(rule.id)
        for name in _strings(item["aliases"]):
            key = normalize_title_key(name).casefold()
            if not key or aliases.setdefault(key, rule) != rule:
                raise ValueError("Empty or conflicting alias")
    obf_aliases = _compile_obfuscated_aliases(bundle.get("obfuscated_aliases", []))
    return CompiledCommunityRules(
        version, digest, groups | releases, releases, MappingProxyType(aliases),
        frozenset(s.lower() for s in _strings(bundle.get("extra_audio_noise_tokens"))),
        _strings(bundle.get("extra_title_prefixes")),
        risk_hints, _channels(bundle.get("tg_web_channels", [])), _channels(bundle.get("tg_web_disabled_channels", [])),
        obf_aliases,
    )


def get_compiled_community_rules() -> CompiledCommunityRules:
    from app.services.license_runtime import active_community_rules

    return active_community_rules().compiled


def get_drive_risk_hints() -> Mapping[str, Mapping[str, int]]:
    try:
        return get_compiled_community_rules().drive_risk_hints
    except Exception as exc:
        logger.debug("Drive risk defaults unavailable (%s)", type(exc).__name__)
        return MappingProxyType({})


def get_drive_risk_hint(drive_type: str, key: str, default: int | None = None) -> int | None:
    drive = str(drive_type or "").strip().lower()
    drive = {"123": "123pan", "189": "cloud189", "139": "cloud139"}.get(drive, drive)
    return get_drive_risk_hints().get(drive, {}).get(key, default)


def get_trad_to_simp_strings() -> tuple[str, str]:
    from app.services.media_parser.normalizers import _TRAD_TO_SIMP_PAIRS

    dedup = dict(_TRAD_TO_SIMP_PAIRS)
    return "".join(dedup.keys()), "".join(dedup.values())


def extract_explicit_tmdbs_and_years(text: str | None) -> tuple[list[int], list[int]]:
    raw = str(text or "")
    if not raw:
        return [], []
    tmdbs = [int(m.group(1) or m.group(2)) for m in _RE_OBF_EXPLICIT_TMDB.finditer(raw)]
    without_tags = _RE_OBF_EXPLICIT_TMDB.sub(" ", raw)
    years = [int(y) for y in _RE_OBF_EXPLICIT_YEAR.findall(without_tags)]
    return tmdbs, years


def _rule_conflicts_with_explicit_signals(
    hit: ObfuscatedAliasRule,
    *,
    explicit_tmdbs: Iterable[int],
    explicit_years: Iterable[int],
) -> bool:
    for tid in explicit_tmdbs:
        if hit.tmdb_id is None or tid != hit.tmdb_id:
            return True
    for y in explicit_years:
        if hit.year is None or abs(int(y) - hit.year) > 1:
            return True
    return False


def lookup_community_obfuscated_alias(
    text: str | None,
    *,
    compiled: CompiledCommunityRules | None = None,
) -> ObfuscatedAliasRule | None:
    """Resolve anti-censorship drama/movie aliases in O(1) from the active signed/builtin TUF rules bundle."""
    raw = str(text or "").strip()
    if not raw or len(raw) > 512:
        return None
    rules = compiled if compiled is not None else get_compiled_community_rules()
    table = rules.obfuscated_aliases
    if not table:
        return None

    explicit_tmdbs, explicit_years = extract_explicit_tmdbs_and_years(raw)
    stripped_tags = _RE_OBF_EXPLICIT_TMDB.sub(" ", raw).strip()

    key = _normalize_obfuscated_key(stripped_tags)
    hit = table.get(key)
    if hit is None:
        head = _RE_OBF_MEDIA_TAIL.sub("", stripped_tags).strip()
        if head and head != stripped_tags:
            hit = table.get(_normalize_obfuscated_key(head))
    if hit is None:
        return None
    if _rule_conflicts_with_explicit_signals(hit, explicit_tmdbs=explicit_tmdbs, explicit_years=explicit_years):
        return None
    return hit


def match_raw_bundle_obfuscated_alias(
    text: str | None,
    entries: Iterable[Mapping[str, Any]],
) -> dict[str, Any] | None:
    """Resolve obfuscated alias directly against an uncompiled bundle dict (used by TUF dry-run & effective resolver)."""
    raw = str(text or "").strip()
    if not raw or len(raw) > 512:
        return None
    table = _compile_obfuscated_aliases(list(entries or ()))
    if not table:
        return None
    explicit_tmdbs, explicit_years = extract_explicit_tmdbs_and_years(raw)
    stripped_tags = _RE_OBF_EXPLICIT_TMDB.sub(" ", raw).strip()
    hit = table.get(_normalize_obfuscated_key(stripped_tags))
    if hit is None:
        head = _RE_OBF_MEDIA_TAIL.sub("", stripped_tags).strip()
        if head and head != stripped_tags:
            hit = table.get(_normalize_obfuscated_key(head))
    if hit is None or _rule_conflicts_with_explicit_signals(hit, explicit_tmdbs=explicit_tmdbs, explicit_years=explicit_years):
        return None
    return {
        "source": "rules_bundle",
        "id": f"obf:{hit.alias}",
        "canonical_title": hit.canonical_title,
        "tmdb_id": hit.tmdb_id,
        "media_type": hit.media_type,
        "year": hit.year,
    }


def resolve_community_obfuscated_for_identify(
    *,
    file_name: str = "",
    parent_dir: str = "",
    directory_title: str = "",
    parsed_title: str = "",
    year: int | None = None,
    media_type_hint: str | None = None,
) -> ObfuscatedAliasRule | None:
    """Production identify_file hook: probe parsed title, file stem, and leaf parent/directory title in O(1),
    refusing any match when ANY explicit TMDB tag, explicit year, or media_type_hint conflicts."""
    from app.services.media_parser import parse_media_path
    from app.services.media_parser.info_path import is_structural_or_library_dir
    from app.services.media_parser.normalizers import is_no_vote_collection_dir
    from app.services.media_parser.types import strip_known_media_ext

    all_tmdbs: list[int] = []
    all_years: list[int] = [int(year)] if year is not None else []
    for ctx_piece in (file_name, parent_dir, directory_title):
        if ctx_piece:
            t_ids, yrs = extract_explicit_tmdbs_and_years(ctx_piece)
            all_tmdbs.extend(t_ids)
            all_years.extend(yrs)

    candidates: list[str] = []
    pt = str(parsed_title or "").strip()
    if pt:
        candidates.append(pt)
    fn_clean = ""
    fn_stem = ""
    if file_name:
        fn_clean = str(parse_media_path(str(file_name), parent_dir="", treat_as_path=False).clean_title or "").strip()
        fn_stem = strip_known_media_ext(os.path.basename(str(file_name))).strip()
    for fn_cand in (fn_clean, fn_stem):
        if fn_cand and fn_cand not in candidates:
            candidates.append(fn_cand)

    file_has_distinct_work_title = bool(fn_clean and not _RE_EPISODE_ONLY_NAME.match(fn_clean))
    parent_segs = [s.strip() for s in str(parent_dir or "").replace("\\", "/").split("/") if s.strip()]
    parent_leaf = ""
    for seg in reversed(parent_segs):
        if re.match(r"^(?:season\s*\d{1,2}|s\d{1,2}|第\s*[0-9一二两三四五六七八九十百]{1,4}\s*季|specials?|sp)$", seg, re.I):
            continue
        parent_leaf = seg
        break
    if parent_leaf and not is_structural_or_library_dir(parent_leaf) and not is_no_vote_collection_dir(parent_leaf):
        if not file_has_distinct_work_title or fn_clean == parent_leaf or pt == parent_leaf:
            if parent_leaf not in candidates:
                candidates.append(parent_leaf)
    dt = str(directory_title or "").strip()
    if dt and dt not in candidates and not is_structural_or_library_dir(dt) and not is_no_vote_collection_dir(dt):
        if not file_has_distinct_work_title or fn_clean == dt or pt == dt:
            candidates.append(dt)

    for cand in candidates:
        hit = lookup_community_obfuscated_alias(cand)
        if hit is None:
            continue
        if media_type_hint in ("movie", "tv") and hit.media_type != media_type_hint:
            continue
        if _rule_conflicts_with_explicit_signals(hit, explicit_tmdbs=all_tmdbs, explicit_years=all_years):
            return None
        return hit
    return None
